# Governed Python Artifact Promotion

- **Slug:** `governed-python-artifact-promotion`
- **Repo:** copilot-extensions
- **Branch(es):** per-slice (see Coordination)
- **Created:** 2026-10-01
- **Status:** Active
- **Vision:** extends `visions/installer/README.md`, `visions/plugin-services/installation-cells/README.md`, `visions/plugin-services/runtime-assembly/README.md`, and the agent-index runtime vision; this effort does not replace any of them
- **Umbrella issue:** [#4876](https://github.com/ThomasMichon/copilot-extensions/issues/4876)
- **Sub-issues:** _pending_

## Guiding Intent

Make Python plugin updates substantially faster by producing reusable,
content-addressed first-party installation inputs during promotion, while
preserving package-feed governance, provenance, cross-platform correctness,
rollback safety, and bounded storage. No release may silently fall back to
a public package index for third-party dependencies, and no release bundles
a complete virtual environment or a single packaged binary as its primary
distribution unit.

Public promotion runners may explicitly source the build toolchain
(`setuptools`, `wheel`, `packaging`) from seasoned public releases. This
approved exception does not apply to managed-device runtime dependency
resolution, does not certify availability on any consumer's governed feed,
and does not permit third-party dependency bytes in published artifact sets.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| _(unassigned)_ | Design, spike, and phased implementation | a dedicated `copilot-extensions` worktree |
| Consumer coordinator | Wheel-byte validation and shared-installer consumer integration | Managed contribution worktree; #4876 |

## Coordination

- **Topology:** independent per-slice PRs (each phase should leave `dev`
  green on its own).
- **Host (owns PRs):** whichever participant opens each phase's PR.
- **Delegates:** none yet.
- **Handoff:** completed phases are journaled here with links to their
  merged PRs before the next phase starts.

## Context

- **Do not duplicate adjacent work.** Installer execution mechanics belong
  to `efforts/active/vendored-installer-engine/README.md`; installation-cell
  ownership belongs to `visions/plugin-services/installation-cells/README.md`;
  deferred on-demand provisioning belongs to
  `efforts/active/tiered-payload-provisioning/README.md`. The agent-index
  thin-client/heavy-server split is **already landed**
  (`efforts/active/agent-index-server-package-split/README.md`,
  `efforts/active/agent-index-engine-daemon/README.md`) - do not re-plan it.
- **What is genuinely missing** (this effort's actual scope): promotion-time
  first-party wheel/manifest generation keyed to payload hash + platform +
  architecture + Python ABI; a governed-feed-aware dependency-closure
  admission policy that accounts for feed propagation lag instead of
  locking to not-yet-available versions; and verified artifact consumption
  with a correct source-build fallback when no matching artifact exists.
- A plugin's own `materialize_main.py` promotion step already vendors its
  `tool.uv.sources` `libs/<lib>` path dependencies into its own tree; those
  vendored libs have no governed-feed identity and must be covered by this
  effort's artifact set too, not just the top-level plugin wheel.
- Baseline measurements (directional, to be re-validated with this effort's
  own spike rather than assumed): representative Windows ZIP sizes around
  12-25 MiB for most plugins; a complete-venv-archive distribution strategy
  was estimated at roughly 400 MiB per OS/arch/ABI tuple, which is why this
  effort does not pursue that as the primary distribution unit.

## Request

> Can promotion pre-build Python installation inputs for plugin packages, so
> that plugin installers can check for a version-matching, hash-verified
> release and download it directly instead of building a virtual
> environment from source on every update? Third-party dependencies must
> never be pulled through a public hosted package index - only through the
> machine's governed, seasoned feed configuration - and the design must
> avoid an excessive version lock that pins a dependency version newer than
> what the governed feed currently carries (governed feeds can lag public
> releases by about a week). A single packaged binary is not an acceptable
> distribution strategy.

**2026-10-10 clarification:** the original request's governed-feed-only
rule remains binding for managed-device dependencies. Public promotion
build tooling has the explicit exception described in Guiding Intent above;
the earlier wording must not be read as requiring public runners to reach a
private consumer feed. Consumer-side admission still checks the actual feed.

**2026-10-13 consumer-policy direction:**

> Whatever has the biggest chance of succeeding in most machine governance situations

The operator delegated the implementation choice, rather than prescribing a
particular resolver or authorizing a governance exception. The
agent-recommended first consumer lane below uses inspected governed-feed
wheels and offline assembly; it does not relax the original feed-only rule.

**2026-10-14 lock-authority clarification:**

> authority-locks

The operator selected **"Keep exact locks; design authority-approved
feed-compatible lock profiles"** after reviewing the conflict between local
re-resolution and the active
[Runtime Assembly vision](../../../visions/plugin-services/runtime-assembly/README.md).
This supersedes the agent's proposed host-side dependency re-resolution.
Profile approval and selection belong to the designated release/installation
authority; host admission realizes that exact selection. It does not relax a
pin to accommodate feed lag.

**Client fallback and release-availability clarification:**

> We do need to have a fallback client-side, if the artifacts don't resolve or their dependencies get blocked, though, to having the client assemble the venv locally
>
> It also looks like dev-to-main had artifact publication fail, so we've introduced a new point of failure

The client-side source-build path is required, not a future optional
enhancement. The normal artifact path retains its exact authority-owned
lock. When that path is unavailable, the same installation authority may
select the verified-source fallback and establish its own explicit exact
installation lock within the release's declared constraints and machine
policy. That is a different, attributable assembly decision, not silent
mutation of the artifact lock. Neither mode can bypass a package block,
seasoning requirement, source-integrity failure or governed-feed routing.
Artifact infrastructure must not become a prerequisite for an otherwise
permitted local source installation.

**Promotion ordering and interim client requirement:**

> Somehow agents are unable to take the latest main promotion due to "unavailable" or "non-matching" artifacts. Is that caused by the work done here? Artifact production needs to be done by the promotion flow, before it declares completion and merges the PR. And for now dependency on artifacts needs to be optional during install and update.

This supersedes the earlier proposal to let an artifact-production failure
pass source promotion. The promotion flow must produce, verify and establish
availability of the exact candidate's artifacts before merging its PR or
declaring completion. A post-merge publisher alone cannot satisfy that gate.
Install and update have a different contract: artifact use remains optional
for now, and their existing governed local-source path must not wait for
artifact rollout/publication proof. Missing or non-matching artifacts are
availability outcomes, not permission to consume invalid bytes or bypass
dependency governance. Preserve source-integrity and artifact-integrity
refusals and the installation authority's explicit path selection.

**2026-10-24 feed-validation direction (public-safe summary):** extend the
canonical release/admission intent with bounded CI validation through redundant
eligible signed-in feed-access workers. Reuse authenticated transport and
production resolver policy, keep credentials local, and require exact, fresh
closure evidence with durable leases, fencing and original-ID recovery.
This is a finite documentation-only design slice; implementation, empirical
probe qualification, CI authorization and lifecycle validation remain with
#7529/#4876, not implicitly assigned to the design author.

## Plan

### Phase 1 - Spike: governed-feed-only install and timing baseline

- [x] **Done (2026-10-02).** Proved a first-party wheel can be installed
      while every transitive third-party resolution uses only the
      machine's governed feed configuration. See Proposal for the evidence
      and method.
- [x] **Done (2026-10-02).** Measured actual governed-feed propagation lag
      across 3 real third-party dependencies - see Proposal. Lag is **not**
      a fixed constant; it varies per package from ~0 days to 65+ days,
      correcting this effort's original "~1 week" assumption.
- [x] **Done (2026-10-02).** Compared from-source vs. verified first-party
      wheel install, cold and warm cache, wall time and physical storage -
      see Proposal. Network-activity comparison (request counts/bytes) was
      not captured; only host/index identity was verified. If a future
      phase needs exact byte/request-count deltas, re-run with a packet
      capture or an HTTP proxy in front of both paths.
- [x] **Done (2026-10-02).** Findings recorded below; later phases should
      treat the lag-tolerant version-selection design as revised by this
      evidence (a dynamic, feed-queried admission check, not a static
      age window).

### Phase 2 - Promotion-built, content-addressed first-party artifacts

- [x] **Builder and promotion wiring implemented (2026-10-12).**
      `tools/build_python_artifacts.py` builds a plugin's own wheel plus
      every vendored `libs/<lib>` wheel it needs, discovering both the
      dev-branch live `editable = true` canonical-reference form and an
      ordinary in-tree vendored copy, recursively. The originally requested
      top-level plugin's own escaping references are validated as a whole
      via `uv_editable_ref.uv_editable_problems`; every reference
      discovered while recursing into an already-found vendored lib (an
      escaping `editable = true` entry, or a non-editable in-tree one) is
      instead validated per-entry with this tool's own structural
      validators, since a vendored lib can legitimately cross-reference a
      sibling vendored lib without `editable = true` -- a pattern
      `uv_editable_problems` was never designed to accept at the
      whole-consumer level. It writes a manifest
      recording the payload hash (a working-tree content hash - not `git
      HEAD`, since promotion's scratch tree is mutated by version bumps and
      materialization before the build runs), the wheel filenames' own
      python/abi/platform tags (with a hard failure on a genuinely
      conflicting tag across the set, never a silent first-match guess),
      each wheel's sha256, and the build-tool `Generator:` actually used
      (read from each built wheel's own `dist-info/WHEEL`, required -
      a wheel with no readable `Generator:` fails the build rather than
      recording an unknown toolchain) - all folded together into one
      `artifact_id`, including every wheel's own digest. **Build
      hermeticity resolved (2026-10-02, second slice):** every wheel is now
      built `uv build --wheel --no-build-isolation` against ONE pinned
      `setuptools`/`wheel` venv (`resolve_toolchain_lock`), resolved once
      and reusable -- unchanged -- across every plugin in a run by passing
      the same `--toolchain-venv` path to each invocation; each built
      wheel's own `Generator:` is verified to match the locked toolchain
      exactly, failing closed on any drift. The manifest's `build_toolchain`
      field is now a structured lock record (`{"packages": {...},
      "provenance": {...}, "lock_id": "sha256:..."}`, schema version 3) rather than schema
      version 1's ad hoc per-wheel generator list, and `lock_id` folds into
      `artifact_id`. Smoke-tested for real: building `agent-bridge` then
      `agent-worktrees` against the SAME `--toolchain-venv` produced
      identical `lock_id`s, confirming the shared-lock mechanism. **Not yet
      done:** live release-lane proof. The `build-python-artifacts` job now
      invokes `promote_release.py --build-python-artifacts-dir` to compose
      the real candidate and build every first-party set in a second,
      disposable checkout with one shared public-runner toolchain. The
      builder remains independently usable. Actual trusted-main signing
      and publication evidence is tracked explicitly in Validation Plan.
- [x] **Contract implemented (2026-10-12).** Native GitHub OIDC attestations
      authenticate both the transfer index and first-party bundles.
      Signing runs without release-write credentials. Verification constrains
      the pinned hosted workflow/source identity; the writer checks exact
      candidate composition before push and actual merge composition before
      immutable GitHub Release publication. Live signing/release proof remains
      a named Validation Plan gate, not an implementation gap.
- [ ] Design and publish authority-approved exact dependency-lock profiles
      for the third-party portion, bound to the selected first-party release
      and its existing provenance identity. Define who approves/selects a
      profile and which approved source supplies its feed-compatibility
      evidence before enabling it. Public CI cannot certify a private feed;
      this does not extend the public build-tooling exception to runtime
      dependencies, add another trust root or distribute third-party bytes.
      The bounded [exact-profile contract](exact-profile-contract.md)
      contributes the authority/selection and engine-consumer seam from #6234;
      its design is approved in #6795 and the inert record/selection slice
      merged in #7044. The release-channel approval adapter merged in #8568
      and installation-owned policy intent in #8494; their repository-only
      planning composition merged in #8586. Independent exact source closures,
      governed admission, real publication and consumer enablement remain open.
      The [zero-configuration amendment](../lean-runtime-dependencies/zero-configuration-defaults.md)
      requires a complete adopting-policy baseline: release profiles preferred,
      automatically selected governed source mode when permitted, and no
      personal approval file or per-dependency prompt as a normal prerequisite.



### Phase 3 - Verified consumption with correct fallback

- [x] Specify the documentation-only [feed-availability validation design](feed-availability-validation.md),
      reconciling release/runtime intent and the earlier promotion/consumer
      boundary. This records the design deliverable only; implementation and
      real qualification remain open in Validation Plan under #7529/#4876.
- [x] Provide the bounded shared wheel-inspection component and complete-set
      actual-byte verification (#8419). Inspection facts do not authenticate
      approval, enable a consumer or replace retained-construction evidence.
- [x] Retain exact wheel-byte snapshots under the existing private input owner
      with explicit count, archive/closure/storage and deadline bounds (#8523).
      Custody evidence alone does not authenticate acquisition or approve reuse.
- [x] Compose complete-profile inspection and retained byte custody with the
      existing immutable constructor and installed receipt/health owner (#8534).
      The explicit closed mode preserves ordinary source seasoning, independent
      venvs, unchanged cached-byte reuse, exact binding invalidation and prior
      selection on failure. No production approval or acquisition is enabled.
- [x] Implement the bounded release-channel whole-profile approval adapter
      through the existing pinned hosted Main attestation verifier (#8568).
      This is not real profile publication, governed feed admission or runtime
      enablement; installation-policy/source-fallback composition remains open.
- [x] Compose existing owner-bound policy intent with release authentication
      in the repository-only planner (#8586). Only explicit or typed approved
      record absence can request permitted source fallback; source verification,
      exact locking and feed admission remain prerequisites to construction.
- [x] Provide explicit retained source-graph candidate export (#8600).
      Only unconditional locally mapped dependencies may be omitted from
      third-party output; ordinary compile retains its directory refusal.
      Exact installation receipt, actual
      governed acquisition and consumer realization remain open.
- [x] Bind independently selected source, native target, declared extras,
      fallback trigger and exact candidate lock through retained resolution
      (#8705). This freezes inputs, not origin approval or governed admission.
- [x] Provide bounded exact-wheel acquisition and actual owner/native-feed
      configuration composition (#8820). Exact trust, file-policy facts and
      retained bytes flow into the existing offline constructor; per-attempt
      counters do not invalidate healthy same-input reuse. This explicit
      preparation API does not enable consumers, approve a live feed or
      complete source/revocation/provider/retention contracts.
- [x] Compose independently authenticated configured source, native exact
      runtime/build locking, governed wheel acquisition and separate immutable
      build tools through the existing source-profile completion owner (#8880).
      Actual built/runtime metadata, installed target and health, build-only
      exclusion and unchanged transaction-level reuse are qualified. This is
      explicit preparation, not default-marketplace authentication, persistent
      offline admission, enabled installation or activation-time revocation.
- [x] Compose the explicit authenticated-source transaction with actual Manager
      installation and persisted unchanged-generation admission (#8991).
      Current source/policy/feed authentication, target, local selection and
      constructor evidence gate reuse; integrity refuses rather than repairing.
      A real fresh process reuses without package-feed access or reconstruction.
      Default marketplace/bootstrap authentication, production dependency
      qualification, dependency-unchanged updates, measured defaults and
      installation savings remain open.
- [x] Provide explicit registered-marketplace source authentication (#9005).
      Actual installed ownership, registration and ledger select a consistent
      native cache; independent acquisition authenticates its exact commit/tree,
      and canonical preparation must match the installed assembly/version.
      Custody and current source/configuration checks remain live through
      consumption. This is a repository-only provider, not normal bootstrap
      integration or measured production installation savings.
- [ ] Complete the reviewed [wheel-input admission slice](wheel-input-admission.md):
      authenticated approval/acquisition, supplied revocation and enabled real
      consumer contracts remain open after the bounded construction component.
- [ ] **Accepted from #6234 (reviewed #6767 helper slice):** realize immutable
      promotion-built helper wheels in independent owned runtimes through this
      effort's admission/consumer/retention boundary. Prove complete closure and
      extras, standalone first install, second-consumer survival after uninstall/
      cache retirement, matched hardlink-aware savings, independent cell/trust
      ownership, two installers/two marketplaces, recovery and rollback. The
      measured experiment is not production admission or completion. Do not add
      a routing broker, shared mutable venv or parallel constructor. Publication
      readiness stays with its existing release objective; merged #6697 is
      evidence, not a delivery owner. No rollout/new-feed/model/corpus authority
      is conferred. #6234 retains its parent and native engine/application work.
- [ ] Teach installers (via the shared installer engine, not a parallel
      mechanism) to locate, verify, and consume a matching artifact set,
      falling back explicitly to the existing client-side source-build/venv
      path when artifact discovery/acquisition fails or its dependency set
      cannot be admitted. An artifact-integrity/provenance failure remains
      a security refusal, not an ordinary fallback trigger. Preserve existing
      immutable-slot assembly, health gates, activation, and rollback.
- [ ] Validate across supported platform/architecture/Python-ABI
      combinations, including a clean-room first install.

#### Bootstrap-safe normal consumer _(agent-recommended; plan approved in #9009)_

The next implementation stretch closes the gap between the explicit providers
above and an actual installer. `libs/installer-engine/installer-engine.ps1`
and its POSIX sibling supply bootstrap helpers; they do not invoke the new
profile owner. Worktrees' `scripts/runtime_install.py` invokes
`installer_engine.numbered_candidate` from its existing Python lifecycle.
Bridge still uses the existing shell construction adapter. Do not assume that
shipping the shared Python engine makes every installer a migrated consumer.
#9006 packages the existing command lifecycle SDK for prepared sources; retain
that implementation and #7028's source/deployment ownership.

The admission tools currently import `packaging` and repository-relative
modules. A fresh bootstrap must neither import them from an incidental host
environment nor install them using the admission code they are needed to run.
Use the following ordered implementation and acceptance gates:

- [x] Extract the existing native feed-projection/capture mechanism into the
      shared installer's standard-library layer. Keep profile selection and
      approval in their current owner; capture consumes its retained native UV
      transaction, not a second configuration reader. Preserve authentication,
      OS trust, redirect policy, seasoning, unsupported-policy refusals and
      secret-safe keyed identities. Preserve existing repository APIs through
      thin compatibility adapters, not copied alternate implementations.
      Implemented and qualified in #9010; this does not admit tooling or enable
      an ordinary consumer.
- [x] Admit the declared admission-tool dependency through a bounded
      standard-library bootstrap, using the existing native compiler, retained
      feed capture, actual wheel inspector/acquisition and immutable constructor.
      Start with the dependency-free `packaging` wheel required by the current
      admission code. Native UV selects its exact governed-feed version/file;
      freeze that lock before construction and require actual metadata to have
      no dependencies, extras or unsupported wheel layout. This restricted seed
      must not grow a requirement/version resolver or execute a source backend.
      Reuse the existing installation-owned immutable build-tool namespace and
      third-party-only constructor mode, not a global mutable tooling venv.
      Bind source/tooling bytes, interpreter, exact lock and effective policy;
      retain custody through health and invalidate reuse on changed inputs.
      Implemented and qualified in #9015. The restricted seed is inert until
      a real consumer supplies its source/policy owner; complete toolkit
      packaging, ordinary enabling and production savings remain open.
- [x] Package the existing admission code and its complete first-party imports
      as a canonical, self-contained installer toolkit. Retain one source of
      truth and the existing payload-generation/materialization conventions.
      Reuse the actual source acquisition/preparation owners; remove repository
      path assumptions rather than reaching into another installed plugin or
      executing a fetched repository's tooling. Run semantic profile validation
      under the admitted tooling interpreter, never via ambient `packaging`.
      Keep public first-party artifacts free of third-party dependency bytes.
      The narrow configuration-root and wheel-inspection owners are separated
      in #9021. #9032 delivers opt-in SDK packaging with full internal
      resources, repository-adapter separation, copied-payload native construction
      and semantic validation under the actually admitted Packaging seed.
      Copied shell/PowerShell adapters retain and execute their sibling assets.
      Reviewed, qualified and merged; ordinary-consumer integration and enablement
      remain the separate unchecked gates below.
- [ ] Connect Worktrees' real installation lifecycle first, preserving its
      `agent-worktrees` owner and runtime root separately from Manager's
      `worktree-manager` component. Carry the actual installed owner through
      self-staging. Compose real release discovery and source-provider selection;
      do not manufacture an unavailable index or relabel a marketplace plugin
      as Manager. Keep source, current policy, acquisition and revocation checks
      alive through the existing health/publication/rollback owner.
- [ ] Qualify and enable that ordinary install/update path only after its full
      bootstrap and consumer tests pass. Missing/nonmatching artifacts may
      select the authority's permitted governed-source fallback; invalid
      artifacts/source never do. A tooling admission failure is not artifact
      absence and cannot silently select an ungoverned installer. Preserve the
      current supported path while the new lane is inert; do not gate ordinary
      installation on artifact publication proof. Migrate other installers
      only through their actual construction/lifecycle adapters.

No new service, approval database, installation authority, constructor, source
resolver or deployment permission is introduced. This plan does not credit
production feed qualification, dependency-unchanged updates or installation
savings. The parent remains Active until its complete Plan and Validation Plan
are resolved.

#### First consumer lane _(authority-lock direction; review before implementation)_

Prefer a portable, invocation-local acquisition boundary over a new proxy,
resident service, administrator-installed egress rule or unrestricted source
build. These additional machine facilities would reduce deployability on
locked-down hosts without themselves proving the package-source contract.

- [ ] Accept only the release/installation authority's selected exact lock
      profile, bound to the verified first-party release. A lag-tolerant
      choice among approved profiles happens at that authority, not inside
      artifact admission. If the artifact path is unavailable, report its
      reason and request the same authority's verified-source fallback;
      admission never invents a closure or silently chooses another release.
- [ ] Preserve a client-local source-build path independent of release-asset
      availability. Build from the independently verified selected source
      payload, using the existing shared engine's staging, health and rollback
      path. The installation authority may resolve an admissible fallback
      closure from the machine's governed feed within declared constraints,
      lock it before assembly, and record source-build mode and the trigger.
      Do not claim the resulting generation realizes the unavailable artifact
      lock. If every permitted dependency choice is blocked, defer explicitly
      rather than bypassing governance or reporting a successful install.
- [ ] Acquire the selected lock's exact wheels only through affirmatively
      approved sources. Preserve named-index authentication and OS trust
      configuration without exposing credentials in argv, logs or receipts.
      Bind download locations and redirect chains to explicit feed trust;
      a trusted index URL alone does not authorize arbitrary linked hosts.
      Preserve each file's feed admission metadata and exclude yanked or
      withdrawn files before exposing the local set to resolution, including
      exact pins. Copying a wheel locally never erases a feed's refusal.
- [ ] Inspect each selected wheel's actual metadata before assembly. Reject
      direct URL, VCS and external-path requirements before their targets are
      acquired, and require a closed dependency set matching the selected
      lock. Require intact distribution identity, wheel tags and file hashes;
      metadata-sidecar hints do not replace verification of actual bytes.
- [ ] Declare finite per-package and total acquisition counts, streamed
      metadata/wheel byte limits, total temporary-storage limits and one
      inclusive acquisition/assembly deadline before fetching. Bound
      concurrent work by those same budgets. Exhaustion fails
      closed without activation; success, failure and cancellation all clean
      up invocation-owned partial inputs. Select measured defaults before
      enabling the lane; admission does not enumerate feed version histories.
- [ ] Assemble solely from the inspected, exact locked wheel set, with
      network disabled for those operations and no ambient cache, index,
      override, dependency re-resolution or build-backend escape. Validate
      the selected lock's extras, markers and interpreter/tag compatibility,
      rather than resolving a substitute closure. Feed availability and any
      applicable machine seasoning policy remain admission conditions, not
      permission to replace a pin.
- [ ] Persist an assembly receipt recording the exact lock/profile identity,
      selected versions/wheel hashes, target and applicable policy.
      Artifact-mode receipts bind the signed artifact manifest digest;
      source-build receipts instead bind the independently validated source
      release identity/digest, exact fallback installation lock and trigger.
      Source-mode proof must remain available without an artifact manifest
      or successful artifact build/sign/publication. Both record the actual
      assembly mode and evidence of existing provenance, not a second trust
      root. Reuse admitted unchanged dependencies without
      requiring feed access, as the Runtime Assembly vision requires.
      Re-evaluate when explicit policy or supplied revocation evidence
      invalidates admission. An unadmitted cache entry is not reusable proof.
      Missing bytes or necessary admission evidence defer without activation.
- [ ] Distinguish artifact-path unavailability from source-build failure.
      A missing compatible artifact wheel or blocked artifact closure may
      invoke the authorized local fallback; source and build dependencies
      still require approved acquisition and applicable policy. Define and
      test build-backend isolation before admitting source-only third-party
      inputs. An unsafe or unavailable fallback leaves the prior generation
      intact with the actual cause, never a public-index escape.
- [ ] Integrate only through the existing shared installer engine after
      acquisition/admission contracts pass. Preserve source fallback for an
      unavailable artifact path and fail closed for a present invalid
      artifact. Native release verification and Windows/POSIX
      first-touch evidence remain prerequisites to enabling consumption.
- [ ] Coordinate with the existing workflow/publisher owners so promotion
      produces, verifies and establishes client-consumable availability of
      exact-candidate artifacts before merging its PR or declaring success.
      Artifact build/sign/publication failures leave that PR unmerged, with
      an explicit failed gate and exact-candidate retry; retain source
      validation, signer/source binding and immutable-asset checks. Any
      final post-merge identity binding must not be the first availability
      check or retroactively stand in for pre-merge production.
- [ ] Keep install/update artifact consumption optional for now. The
      authorized governed local-source path remains usable for an already
      selected release when artifacts are missing, non-matching or
      unavailable, without an agent-imposed publication/rollout-proof gate.
      Preserve dependency governance, immutable staging, health checks and
      integrity refusal; source fallback is not an authorization to install.

### Phase 4 - Retention, provenance, and documentation

- [ ] Define artifact retention/GC with physical-storage accounting and
      provenance/licensing review.
- [ ] Document the artifact contract, rollback behavior, and feed-lag
      diagnosis for operators.

## Open Design Questions and Resolved Promotion Decisions

Earlier review rounds on this effort surfaced several real design gaps
worth preserving as named open questions, deliberately **not** pre-solved in
this planning document. Promotion decisions belong to Phase 2; consumer
feed/admission decisions belong to Phase 3. Each requires a concrete,
verified answer against its actual repository or machine configuration:

- **Feed model:** a public runner's own resolution cannot certify another
  consumer's governed feed. Trusted promotion may request bounded validation
  from redundant eligible feed-access workers over the existing authenticated
  transport. The [feed-availability validation design](feed-availability-validation.md)
  specifies this proposed extension; it does not establish that a CI identity,
  durable work API or production worker route is already available.
  Install-time admission remains independently binding.
- **Lag-tolerant version selection:** a public version or age floor does not
  establish availability on a particular governed feed.
  **Phase 1 evidence (2026-10-02): lag
  is not a fixed ~1-week constant** - measured at 0 days (pydantic,
  uvicorn) to 65+ days (fastapi) across just 3 real dependencies of one
  plugin. The designated installation authority queries actual feed
  availability when choosing an approved exact profile or establishing an
  authorized source-fallback lock within declared constraints. Admission
  realizes that exact selection; it never silently relaxes an existing lock.
  Required seasoning remains an additional eligibility floor, not an
  estimate of feed propagation. See Proposal for the full measurement.
- **Trust root -- resolved (2026-10-01):** `.github/workflows/validate-and-promote.yml`'s
  `promote` job confirms "branch-protected committed metadata" does **not**
  hold as a trust root here: `main` carries a zero-bypass PR-required
  ruleset, but the candidate PR that lands on it is itself authored and
  squash-merged by `APERTURE_RELEASE_TOKEN` (a fine-grained PAT scoped
  Contents: Read/write + Pull requests: Read/write -- see that job's
  `env.GH_TOKEN` and its surrounding comment block). Any digest committed
  to `main` by this same pipeline is only as trustworthy as that one PAT --
  an attacker (or bug) that can push the artifact can push the matching
  digest too. The fix is to root trust in a signer this PAT does not
  control: GitHub's native Artifact Attestations
  (`actions/attest-build-provenance`, Sigstore-backed, keyless OIDC
  signing). The signing identity is GitHub's own short-lived OIDC token for
  that exact workflow run/job/ref (subject binds repo + workflow path +
  ref), independently verifiable via `gh attestation verify` against
  Sigstore's public transparency log -- not a value this repo's own commits
  or `APERTURE_RELEASE_TOKEN` can produce. Neither `id-token:` nor any
  `attest`/`sigstore`/`cosign` usage exists anywhere in `.github/workflows/`
  at design time (confirmed absent in both `ci.yml` and
  `validate-and-promote.yml`). Phase 2 now provides this through the
  credential-separated `python-artifacts` job; it does not reuse repo-write
  authority as an authentication root.
- **Credential separation -- resolved (2026-10-01):** confirmed against the
  actual configuration (`validate-and-promote.yml` lines ~104-108 and
  ~455-510): the `promote` job's `main-promotion` environment holds both
  repo-write authority (`APERTURE_RELEASE_TOKEN`) and would be the natural
  place to also build/publish artifacts -- that single job must **not**
  be the one requesting the attestation's `id-token: write`. Phase 2 must
  run artifact build + attestation signing in a job/step that does **not**
  have `APERTURE_RELEASE_TOKEN` in scope (e.g. a separate job keyed only to
  `needs.gate.outputs.sha`, with its own minimal `permissions: id-token:
  write` and no `contents: write`), so that compromising the PAT does not
  also grant the ability to forge a passing attestation, and vice versa.
  This is the concrete form of "an independently constrained publisher
  credential" named in the original finding.
- **Build hermeticity -- resolved (2026-10-02):** confirmed every
  `pyproject.toml` in `plugins/` and `libs/` (43 files surveyed) uses the
  same `setuptools.build_meta` backend with an open-floor `requires`
  (`setuptools>=68.0`, `>=83.0.0`, or `>=84.0.0` depending on the package --
  never an upper bound or exact pin). A single shared backend simplifies
  the fix: Phase 2 must not rely on pip/`uv`'s normal PEP 517 **isolated**
  build environment (which silently resolves "whatever satisfies the floor
  today," unrecorded and unreproducible run-to-run). Instead, promotion
  resolves one shared **build-toolchain lock** per promotion run (exact
  `setuptools`/`wheel` versions, resolved from a governed feed on managed
  machines, or seasoned public releases in the explicitly opted-in public
  promotion-runner mode),
  installs it into a controlled build venv, and builds every plugin/lib
  wheel in that run with `--no-build-isolation` against that one locked
  venv. The resolved toolchain lock's hash becomes a component of each
  artifact's identity key alongside payload hash + platform + architecture
  + Python ABI (not a replacement for those fields), and the exact pinned
  versions are recorded in the artifact manifest -- so two promotions that
  happen to use different setuptools versions are naturally different,
  auditable artifact identities instead of a silent same-identity byte
  mismatch.
- **Vendored first-party libs -- resolved (2026-10-01):** `tools/materialize_main.py`
  already enumerates exactly the set this effort needs. Its
  `materialize_uv_editable_ref_into()` walks each consumer's
  `[tool.uv.sources]` entries, materializes every referenced `libs/<lib>`
  (recursing into a materialized lib's own nested `[tool.uv.sources]`
  entries), and accumulates them in a `materialized_libs` set -- each
  materialized `libs/<lib>/` carries its own untouched `pyproject.toml` and
  is independently buildable as a normal wheel. Phase 2 should reuse this
  exact enumeration (not re-derive it) as the authoritative per-plugin
  artifact set: the plugin's own wheel plus one wheel per entry in
  `materialized_libs`, each keyed by the same payload-hash + platform +
  architecture + Python-ABI identity scheme.
- **Publication channel -- resolved (2026-10-01):** GitHub Release assets,
  confirmed consistent with an existing precedent already in this repo:
  `ci.yml` (~line 636) already consumes a third-party dependency (`psmux`)
  via a deterministic `.../releases/download/v<version>/<fixed-filename>`
  URL. Phase 2 adopts the same shape for first-party artifacts: a
  deterministic tag per plugin/version (`<plugin>-v<version>`).
  **Refined by the 2026-10-12 integration:** each asset is a ZIP named
  `<plugin>-<version>-<artifact-id-digest>.zip`, containing the schema-3
  manifest, plugin wheel and declared vendored-lib wheels as one verified
  set. The signed transfer index binds the complete candidate/project set
  and every bundle digest. Content-addressed filenames permit independent
  rebuilds without overwriting an existing asset. Consumers discover these
  bundles through the deterministic release tag, not fixed per-wheel assets;
  no separate discovery service is required.
- **Wheel-tag semantic compatibility:** an artifact set's
  python/abi/platform tag reconciliation
  (`build_python_artifacts.overall_identity_tags`) currently treats any two
  differing, non-universal tags in the same slot as a hard conflict
  (strict string equality or fail closed) -- deliberately conservative, but
  not semantically correct: e.g. an `abi3`-tagged wheel is genuinely
  compatible with any `cp3x`-tagged wheel for a newer interpreter (CPython's
  stable ABI), and manylinux platform tags have their own compatibility
  hierarchy, neither of which this reconciliation understands. **Not yet a
  real problem**: every plugin/lib in this repo is pure-Python
  (`py3-none-any`) today (confirmed by the Build hermeticity survey above),
  so this never fires in practice. Resolving it concretely (a real PEP
  425/600-aware compatibility resolver, or an explicit target-tag-set
  validation approach) is deferred to whichever future phase first needs to
  build a platform-specific artifact -- not solved speculatively here, per
  this effort's own established pattern of naming real gaps rather than
  pre-solving unneeded generality.
- **Public-runner toolchain resolution -- resolved (2026-10-10):**
  `validate-and-promote.yml` runs on public GitHub-hosted runners, which
  cannot reach the corporate governed feed `resolve_toolchain_lock`
  otherwise requires (it fails closed without one, by design, correct for
  every OTHER caller of this tool on a managed machine). Raised to the
  operator rather than silently decided. Resolution: the public runner
  resolves the build toolchain (`setuptools`/`wheel`/`packaging` -- build
  tooling, not a plugin's own distributed runtime dependency closure)
  through public PyPI directly, but pinned to a **seasoned** (minimum-age)
  version rather than unqualified "latest" -- approximating what a real
  governed feed would likely already carry by the time a managed device
  consumes a release built this way, not an exact substitute for querying
  one directly. See `tools/seasoned_public_feed.py` and this Journal's
  2026-10-10 entry. The API/CLI now expose an explicit `seasoned-public`
  build-tooling mode with policy/pins/interpreter-bound reuse and manifest
  provenance. The actual promotion job now invokes this mode explicitly.

## Validation Plan

- [x] Qualify the self-contained admission toolkit (#9032). All 3,811 admitted
      units pass within the unchanged 300-second bound, with 520 source bindings,
      no prohibited effects and independent committed-source verification.
      All 31 selected hosted native jobs pass on the qualified code head,
      including admitted-interpreter semantic execution, payload-only source/
      offline construction and reuse, copied shell/PowerShell adapters, both
      Manager layouts and the six pinned-real-backend constructor rows.
      The final docs-only head has identical runtime/test/workflow bytes,
      current Copilot approval, resolved threads and required green CI.
      This qualifies delivery and isolated first touch, not ordinary installers,
      production-feed access, enabled defaults, measured savings or rollout.
- [x] Qualify the narrow admission import owners (#9021). All 1,836 admitted
      pure units pass under the unchanged effect rules and 300-second bound;
      30 focused native contracts preserve source acquisition, copied-tool
      export, materialization and isolated imports with unrelated owners refused.
      The shared-root fixture correction passes 98 Manager inventory/update/
      configuration tests. All 29 selected hosted native jobs pass on unchanged
      production code. This does not qualify complete toolkit packaging or
      semantic execution under the admitted tooling interpreter.
- [x] Qualify the restricted dependency-free Packaging seed (#9015).
      All 29 selected native jobs pass,
      including Linux/Windows seed compilation, controlled TLS acquisition,
      actual offline tooling health/reuse and POSIX interpreter-link custody.
      The 1,824-case admitted unit packet passes with coverage under the
      unchanged 300-second bound. Actual owner CLI selection and exact frozen
      cutoffs are retained; intentionally dropped settings refuse before
      resolution or HTTP. Fresh copied-payload `-I -S` import/inspection does
      not load ambient Packaging or repository tools.
      This does not qualify the complete toolkit or ordinary
      fresh/existing installation, production feeds, enabled defaults,
      dependency-unchanged offline discovery, measured savings or rollout.
- [x] Qualify the standard-library native feed-capture extraction (#9010).
      The exact admitted unit packet passes 1,800 cases with coverage inside
      its unchanged 300-second bound. All 27 selected Linux/Windows/macOS
      native jobs pass on the reviewed head, including actual retained feed/
      source compilation, acquisition, profile/Manager compatibility and
      copied-payload `-I -S` first touch without Packaging or repository tools.
      Current-head approval, no review threads and required green CI qualify
      this mechanism only, not tooling installation, ordinary consumer
      enablement, production feed eligibility, measured savings or rollout.
- [ ] Qualify bootstrap-safe admission and the actual ordinary consumer:
      isolated `-I -S` first-touch imports without repository paths or site
      packages; actual governed native compilation/acquisition and installed
      tooling health; a dependency-bearing or malformed seed, unsupported
      configuration, changed bytes/policy and forged source all refuse before
      publication. Prove no backend execution or unapproved endpoint request,
      bounded child settlement and invocation-owned cleanup. Then exercise real
      Windows/POSIX installer entry points on fresh and existing installations,
      with artifact outage versus integrity refusal, retained unchanged reuse,
      exact component ownership and prior-selection/rollback preservation.
      Keep existing lifecycle-SDK packaging and mixed-version callers working.
      Record measured cold/warm time, network and physical storage before
      selecting default budgets or claiming a faster normal installation.
      A December 27 Linux x86-64 control exercised independent Bridge and
      MCP installer entrypoint sections and disposable removal with native
      CPython 3.12.16 and UV offline. MCP fresh construction took 1.19-1.21 s
      and reuse 1.14-1.17 s. Bridge first construction across install/update
      took 1.22-1.26 s, then 1.14-1.16 s for a second fresh target with warm
      tooling. Each fresh candidate venv held 64 KiB of allocated regular-file
      data, counted once per inode; MCP reuse created no candidate files.
      These are component timings, not whole-install savings or measured
      network transfer. Native Windows/Darwin and the full two-marketplace
      lifecycle and concurrency matrix remain open.
- [x] Qualify the explicit registered-marketplace source provider. #9005's final
      head passes required CI, all 22 selected Linux/Windows native jobs and
      Copilot approval, with both review threads resolved. Actual Git/ledger/
      preparation controls reject forged cached commits, changed closures,
      ambiguous caches and version/configuration changes; preserve selected
      older source; separate marketplace owners; honor explicit native homes
      and empty environments; and qualify Windows source paths over 260
      characters. This does not qualify default bootstrap, production feed/
      closure eligibility, measured savings or rollout.
- [ ] Implement and qualify the [feed-availability validation contract](feed-availability-validation.md#implementation-validation-plan)
      under #7529 and #4876: exact production-resolver coverage, admitted probe
      semantics, durable claim/fence recovery, real worker failover and CI
      routing, and owned installation/update/rollback/stop. This is future
      implementation, not completed by accepting the documentation-only design.

- [x] Qualify explicit Manager source installation and cross-invocation reuse.
      #8991's final head passes required CI and all 17 selected hosted native
      Linux/Windows/macOS jobs. A clean current-head owner-authored Comment
      has no concrete findings or unresolved threads. Real Manager cases
      cover absolute/no-PATH and command-selected UV, account/resolver changes,
      source-profile version checks, provenance-corruption refusal and genuine
      health repair. Controlled authentication changes invalidate the keyed
      policy identity without persisting credentials. This does not qualify
      default bootstrap, live production dependencies or measured speedup.
- [x] Qualify explicit authenticated-source preparation and the composed
      source-profile owner. #8880's final head passes required CI and all 11
      selected native Linux/Windows/macOS jobs, with fresh/reused tools-target
      refusal, precompile feed-policy refusal, real build-only requirements,
      backend descendant settlement and actual offline runtime health/reuse.
      The 1,792-case admitted unit packet passes under the unchanged 300-second
      whole-execution budget. Current-head review has no open issues and every
      thread is resolved. This does not credit a live feed, default provider,
      installation speedup, persistent offline admission or production caller.
- [x] Qualify bounded exact-wheel preparation with real TLS/authentication,
      pre-request redirect refusal, independent count/byte/storage/deadline
      bounds, worker settlement, offline installed health and unchanged-input
      reacquisition/reuse. #8820's final head passes required CI and all six
      selected Linux/Windows wheel-input, runtime-policy and compiler jobs.
      Review has no retained concrete findings; all threads are resolved.
      Live governed-feed/profile publication, broader providers, supplied
      revocation and enabled real consumers remain distinct open gates.
- [x] Qualify selected source-lock binding with canonical retained inventory,
      copy-time mutation/restoration refusal, native target override refusal,
      whole-preflight deadlines and context-owned cleanup. #8705's repaired
      head passes 562 development controls (one POSIX-only Windows skip), the
      unchanged 1509-unit packet, required CI, both selected Linux/Windows
      compiler jobs and approval with no unresolved findings. No production
      consumer, origin authentication or governed acquisition is credited.
- [x] Qualify the bounded source compiler with native dated-feed retention,
      transitive seasoning/hashes, recursive local mappings, root-metadata
      registry identity preservation, inactive marker/extra and context-only
      ambiguity refusal. #8600 passes 421 development controls (one POSIX-only
      Windows skip), the current 1509-unit packet, final-head required CI,
      native Linux/Windows compiler jobs and clean approving review.
      This is candidate export, not source-origin or governed-feed admission.
- [x] Qualify the bounded policy/release planning composition with the real
      installation owner, fresh no-file defaults and isolated Python first
      touch. Malformed preferences, foreign/invalid/pending owners and supplied
      subject authentication failures refuse on every availability branch.
      #8586's final head passes required CI, all four selected Linux/Windows
      native jobs and Copilot approval with no unresolved findings. This is not
      governed source-lock, acquisition or production-consumer proof.
- [x] Qualify the bounded release-approval component with complete manifest/
      first-party binding, independent selection facts, forged origin refusal,
      exact private subject custody, inclusive byte limits and failure/timeout/
      cancellation cleanup. Final-head Linux/Windows wheel and policy lanes,
      macOS guardian follow-through, required CI and review pass for #8568.
      Attestation backend responses are synthetic; a live profile-bearing
      release and whole fresh-adopter/runtime admission remain open.
- [x] Prove the bounded closed-wheel constructor component with real independent
      fresh venvs, a transitive closure and a 97-wheel closure, actual installed
      origins/health, unchanged cached-byte reuse, altered binding/receipt/
      distribution refusal, cancellation and selected-prior preservation.
      Final-head Windows/Linux source-profile, inspected-wheel and real
      first-party artifact lanes pass for #8534. This is component evidence,
      not authenticated feed/default-policy or production consumer acceptance.
- [ ] Prove the trusted default-branch promotion workflow builds, signs and
      publishes real artifact sets for the exact merged candidate. Record
      native signer identity, bundle/manifest digest agreement and immutable
      retry evidence; local mocks do not complete this release-lane gate.
      [Run 52052465449, attempt 1](https://github.com/ThomasMichon/copilot-extensions/actions/runs/52052465449/attempts/1)
      signed the set for Dev `897243987bed2`, then completed client readback
      at 04:12:21 UTC before opening the [exact candidate PR #17457](https://github.com/ThomasMichon/copilot-extensions/pull/17457)
      at 04:12:25 and merging candidate `6a56d2e0018f` at 04:18:55 on
      December 27. Independent verification pinned the GitHub-hosted
      `validate-and-promote.yml` workflow and `main` source at `495d1a236b9e`
      and matched all 22 public bundle hashes to the signed index. The
      [failed attempt 52054968973/1](https://github.com/ThomasMichon/copilot-extensions/actions/runs/52054968973/attempts/1)
      skipped signing, publication and merge; it failed before publication.
      Partial-upload and replay behavior passed in fixtures, but a retained
      same-candidate hosted publication failure and retry remains unverified.
- [ ] A clean-cache test proves third-party resolution uses only the
      governed feed; verify the effective `uv`/`pip` configuration
      independently and never log credentials.
- [ ] Feed-lag tests prove the consumer-side admission check blocks
      consumption when an exact selected artifact is unavailable on the local
      governed feed, names the missing artifact, and retains the previous
      generation until the authorized fallback succeeds. Authority tests
      select/lock an admissible source-build closure without mutating the
      artifact lock or using a public index; the consumer cannot invent or
      silently switch a profile. If both paths are blocked, no activation occurs.
- [ ] Feed-admission fixtures present a compatible newer yanked wheel,
      an exact pin to it, and a previously admitted cached wheel subsequently
      invalidated by supplied withdrawal evidence. New acquisition and
      explicitly invalidated reuse exclude refused files; they never select
      an older substitute locally. Unchanged admitted dependencies remain
      reusable without a feed request when no policy/evidence invalidates them.
- [ ] Controlled feed/redirect tests admit only explicitly trusted download
      chains and reject untrusted hosts or insecure redirects before their
      endpoints receive a request. Named-index authentication and OS trust
      settings work without credential exposure in argv, logs or receipts.
- [ ] Real wheel fixtures with direct URL, VCS and external-path requirements
      prove rejection before those targets are acquired or passed to the
      resolver. Altered metadata, mismatched distribution/tag identity and
      forged sidecar hints fail against the actual wheel bytes.
- [ ] Offline subprocess tests poison ambient indexes, caches, overrides and
      backend discovery, and observe zero network requests or source-backend
      execution during assembly. Exact locked closures with extras, markers
      and target-tag differences prove validation cannot invoke a resolver,
      fetch an unlisted dependency or substitute another version inside the
      selected artifact lock. Source-build tests separately prove permitted
      local assembly, governed build-dependency acquisition and refusal of
      unsafe source backends, with no public fallback.
- [ ] Receipt-reuse tests independently change the artifact manifest digest
      in artifact mode, source release identity/digest and fallback trigger
      in source mode, and assembly mode, wheel bytes, target
      interpreter/platform, lock/profile identity and effective policy in
      both modes. Each mismatch refuses reuse before slot activation.
      Matching source-mode reuse needs no artifact manifest; matching reuse
      preserves the selected pins and hashes without trusting ambient caches.
- [ ] Acquisition stress tests independently reach the per-package/total
      acquisition, metadata/wheel byte, temporary-storage and inclusive-time
      limits, including oversized/cyclic lock records and cancellation. Each
      refuses without activation and cleans up partial inputs; completed
      reuse and caller-owned inputs remain intact. Cold/warm measurements
      justify finite default budgets before consumer enablement.
- [ ] Manifest/trust-root tests reject a wrong payload/ABI/platform, an
      altered artifact digest, or a mismatched dependency closure before
      activation.
- [ ] A test distinguishes "no artifact published" (safe from-source
      fallback) from "published artifact fails verification" (fail closed
      with diagnostics, never fall back).
- [ ] Native client tests cover missing assets, discovery/download outage and
      blocked artifact dependencies while source inputs and an admissible
      governed closure remain available: each explicitly falls back, builds
      and health-checks a local venv, records the actual fallback lock/mode,
      independent source identity/digest and trigger without requiring an
      artifact manifest, and activates atomically. Tampered artifacts,
      blocked fallback choices and fallback build failures cannot activate
      or alter the prior slot.
- [ ] Client tests corrupt source payload bytes, source release identity and
      its expected digest independently, with no artifact manifest present.
      Each refuses before any build/backend execution or slot activation;
      source-mode receipts cannot legitimize unverified source inputs.
- [ ] Release tests inject artifact build/sign/upload failure or an
      unavailable/non-matching candidate asset while source validation
      passes: promotion remains failed/incomplete and its PR unmerged.
      A successful run proves exact-candidate production, verification and
      availability before merge; exact-candidate retry cannot overwrite
      immutable assets. Source-validation/provenance failure also blocks.
      Separately, install/update of an already selected verified source
      release succeeds through its governed local-build path with artifact
      acquisition unavailable; no artifact-publication proof is required.
- [ ] Cold/warm source-build and artifact paths report comparable wall
      time, network, and physical storage, measured against Phase 1's
      baseline.
- [ ] Windows and POSIX clean-room install/update tests prove path-correct
      slots, health-gated activation, rollback, and from-source fallback.

## Proposal

### Phase 1 spike evidence (2026-10-02)

**Method:** built real wheels for `agent-bridge` and all 9 of its
materialized `libs/<lib>` path dependencies (`ssh-manager`,
`credential-relay`, `zdd`, `single-instance-lease`, `config-migrate`,
`plugin-resolve`, `agent-procutil`, `dropin-registry`,
`plugin-activation`) via `uv build --wheel` from this `dev`-branch
checkout. Installed the `agent-bridge` wheel with `uv pip install
--find-links <local dist dir> <wheel>` into fresh venvs using an explicitly
configured package index. Compared against installing the same plugin
directly from its project directory (today's real from-source path). All
timings are single runs on one Windows host - directional, not statistically
rigorous.

**1. Configured-index-only resolution - proven.** The full verbose (`-v`)
install log was searched for every contacted host. No request reached an
unconfigured public index. Every third-party dependency
(`fastapi`, `uvicorn`, `starlette`, `h11`, `wsproto`, `pyyaml`, `pydantic`,
`pydantic-core`, `annotated-types`, `anyio`, `click`, `idna`,
`typing-extensions`, `typing-inspection`, `agent-client-protocol`) resolved
through the configured package index. The 9 first-party vendored-lib names
(`agent-ssh-manager`, etc., which do not
exist on any public index) were also checked against the configured index
first and fell back to the local `--find-links` wheels only once the feed
had no matching name - confirming the governed feed is consulted
uniformly for every name, with no special-cased bypass.

**2. Feed propagation lag - measured, and the "~1 week" assumption does not
hold uniformly.** Compared the governed-feed-resolved version of each
third-party dependency against PyPI's actual release history
(`pypi.org/rss/project/<name>/releases.xml`) as of 2026-10-02:

| Package  | Governed feed resolved | PyPI latest (as of 2026-10-02) | Lag |
|----------|------------------------|----------------------------------|-----|
| fastapi  | 0.141.1 (released 2026-07-29) | 0.142.2 (released 2026-09-30) | ~65 days, 2 minor versions behind |
| pydantic | 2.13.5 (released 2026-08-28)  | 2.13.5 is PyPI's latest stable (2.14.0 betas excluded) | ~0 days |
| uvicorn  | 0.54.0 (released 2026-09-25)  | 0.54.0 is PyPI's latest | ~0 days (7 days old, but current) |

Lag varies from 0 to 65+ days across just 3 real dependencies of one
plugin - it is not a fixed constant tunable with a single universal age
window. This revises the Lag-tolerant version selection Open Design
Question above: Phase 3's installation authority needs actual governed-feed
availability for profile selection or an authorized source-fallback lock;
an assumed age constant cannot substitute for that evidence. Admission
does not re-resolve the selected lock.

**3. Timing and storage - wheel-based install is faster, markedly so
warm.**

| Scenario | From source (today) | First-party wheel (proposed) | Delta |
|----------|---------------------|-------------------------------|-------|
| Cold (no `uv` cache) | 24.4 s | 20.6 s | ~16% faster |
| Warm (`uv` cache populated) | 15.2 s | 5.7 s | ~63% faster (2.7x) |

First-party artifact storage cost is small relative to third-party deps:
the 10 built wheels (`agent-bridge` + 9 libs) total ~0.89 MiB; the fully
installed venv (including all third-party packages) is ~14.8 MiB - so the
content-addressed first-party artifacts this effort proposes storing are a
small fraction of total install footprint, consistent with the "bounded
storage" goal. `agent-bridge`'s vendored libs are small pure-Python
packages, so the cold-case win is modest here; a plugin with heavier
build steps (e.g. anything invoking a native/compiled extension, or
`agent-index`'s much larger footprint per the Context section's baseline
measurements) would be expected to show a larger cold-case delta - not
yet measured directly.

**Not yet done:** exact network request-count/byte deltas (only host
identity was verified, not volume); a POSIX/Linux run (Windows only so
far); and a larger plugin than `agent-bridge` to test whether the cold-case
win grows with build complexity.

## Journal

### 2026-11-11 - Reconcile current source before further qualification

The [source reconciliation record](journal/2026/11.11-current-source-reconciliation.md)
preserves retained admission and current packaging behavior, fixes a real
build-backend import regression and records sixteen focused native passes.
Complete current-source qualification and publication remain open.

### 2026-11-11 - Bound and overlap the two fresh interpreter probes

The [focused qualification record](journal/2026/11.11-paired-interpreter-probes.md)
records seven passing native Windows controls without a cache, source-verification
waiver or larger deadline. Complete native and ordinary-unit qualification remain
open; this is not yet an end-to-end performance result.

### 2026-11-11 - Native admission phase diagnostic remains a nonpass

The [phase record](journal/2026/11.11-native-admission-phase-diagnostic.md)
attributes the bounded witness to source-wheel construction and fresh verification,
not an established post-publication deadlock. All original qualification limits
and remaining acceptance gates stay open.

### 2026-11-05 - Keep native lease acquisition outside actor-free units

The current 4,167-node unit attempt exposes three Windows skips from newly
admitted tests that explicitly acquire POSIX kernel leases and inspect native
mode privacy. It also exceeds the unchanged 300-second bound near 93 percent.
All four Jobs close and the sandbox is removed normally; this is a non-pass,
not partially qualified unit evidence.

The three native cases move unchanged in purpose to
`libs/versioned-runtime/tests/test_runtime_lease_privacy.py`. The Linux
source-build `overlap` lane executes them explicitly. Portable ACL and
first-touch call-boundary controls remain in the actor-free module; its
source digest is reviewed and refreshed. The actor-free inventory is now
4,164 nodes with the same 599 source files, 253 coverage targets and
300-second bound. No production source, permission, trust or runtime budget
changes accompany this classification correction, and native execution is
still owed on its actual supported host.

The cached-validator native attempt also remains a non-pass: preparation falls
to approximately 2.5 seconds, but the cold-target scenario still exceeds the
aggregate after selection publication and before settlement/independence.
Its exact controller and sandbox are gone. A measured fresh Windows TLS-root
batching experiment is slower with behavior-preserving fallback, so no
production TLS change is made. Current native latency and complete unit
qualification remain open.

### 2026-11-05 - Preserve capability selection through qualification tracing

The native witness's timing decorators now preserve each wrapped callable's
signature. Without that metadata, the seed adapter could legitimately select
its older source-aware callback and raw-pin path even when the executing
helper supports the new source-owner hook. That conservative fallback was
valid evidence for the earlier run, but did not exercise the intended current
capability and repeated the origin check.

The positive full-native witness now also requires an actual callable
`source_verifier` argument at seed entry. Timing output, original target
probes, source and policy checks, retained custody and all operation/aggregate
budgets remain unchanged. Current-head qualification must exercise this path
before publication; mixed-helper fallback controls remain separate.

Two fast controls execute the actual embedded parent/child trace helpers,
checking both capability discovery and callback forwarding without provisioning
a runtime. They form a separate qualification prerequisite through the normal
source-bound validator-environment owner.

The first current-hook run reaches actual selection publication but exceeds
the unchanged aggregate before settlement and independence: 823.875 seconds
of test allowance and 926.47 seconds including preparation and cleanup.
Validator-environment preparation consumes approximately 76 seconds; the
controller and sandbox settle. This remains a non-pass. The next run may reuse
the runner's normally fingerprint-checked validator environment after the fast
controls, while retaining a fresh disposable installation target and every
source, feed, construction, teardown and aggregate deadline.

### 2026-11-05 - Reconcile the qualified slice with current development inputs

The qualified tip is retained before replaying its thirteen commits onto
development commit `099c2098b4`. Reconciliation conflicts were confined to
generated footprint digests and unit source-admission hashes; executable
changes merged without conflict. Intermediate hashes remain fail-closed until
the combined source is reviewed, rather than borrowing either side's old
verification as approval.

The canonical payload generator refreshes the newly committed self-contained
toolkit with the retained-origin, artifact-input and source-owner changes.
The footprint owner refreshes producer digests without changing contract
revision 36. Final source-admission review retains all upstream additions:
the combined packet has 4,167 nodes, 599 source files and 253 coverage targets,
still under the same 300-second limit. Reviewed hashes reflect the combined
source, including preserved hashing/copy progress, explicit-root build
validation and actor-boundary fixture updates.
One explicit upstream contract migration replaces five legacy per-host
allowlist cases with four configured-feed cases. HTTPS and public-index refusal
remain enforced; every other previously qualified case and every upstream
case is retained. This is not a timeout-driven omission.

The earlier native and unit results remain exact evidence for their retained
qualified inputs, not blanket qualification of these new upstream bytes.
Current generated-source consistency, module caps, source admission and the
13-plugin install contract pass. Focused copied-toolkit delivery passes ten
cases with one Windows-inapplicable POSIX skip. All forty admitted strict
projects pass MyPy on both declared Linux and Windows targets; the interrupted
seventeen-project packet is replaced by complete groups of at most four,
each within the unchanged 240-second packet bound. Pending projects are not
claimed as type-qualified.

Immutable current-head unit/native qualification is still owed before
publication. Ordinary enablement, rollout and all remaining parent completion
gates stay open.

### 2026-11-05 - Full native publication and runtime independence qualified

The complete opt-in native witness passes at `c2c60d34e7`: 861.23 seconds
for the test and 894.11 seconds including preparation and cleanup, within the
unchanged 900-second aggregate. All 17 wheel builds finish below 30 seconds.
The actual Worktrees constructor publishes its deployment manifest and
current-version selector, verifies publication under its own interpreter and
passes the independence probe with its tooling slots hidden. Source and
tooling contexts settle, and the exact controller and sandbox are gone.
This is disposable qualification, not ordinary enablement or rollout.

The next canonical unit attempt refuses before executing tests because five
source hashes predate reviewed changes. The admission review compares every
changed source against the last qualified commit: two module introductions,
the explicit shared-error re-export, and the seed/configuration source-owner
hooks already covered by focused native controls. Only those five hashes are
updated; all 4,146 nodes, 593 source files, 250 coverage targets and the
300-second whole-packet limit are preserved. The refused attempt closes all
four Jobs and removes its sandbox normally.

No runtime source changes accompany this admission/journal update. A new
immutable current-head unit packet and its independent verification are still
owed, alongside hosted platform evidence, publication/review/merge and the
remaining parent objectives.

### 2026-11-05 - Keep fresh source verification with its retained owner

The full native witness still exceeded the unchanged 900-second aggregate
limit before runtime publication: 819.953 seconds in the test allowance and
919.50 seconds including preparation and cleanup. All 17 wheel builds stayed
below 30 seconds; that is not publication or independence proof. The exact
controller and sandbox settled.

A separate bounded real-source seed diagnostic passed in 188.41 seconds,
after a 26.259-second fixture-preparation packet. Its profiled ready-seed
verification took 5.685 seconds, with origin authentication the largest
component. Feed rechecks, interpreter probes, wheel and tooling checks remain
unchanged.

The source-configuration boundary now optionally delegates full fresh
authentication of its exact payload and identity to the held source owner.
The source-build adapter uses that callback once per composed verification,
retaining current policy, native settings, revocations, requirements and
independent retained/compact-byte checks. Omission preserves the independent
source-identity path; this introduces no persistent verification cache,
serialized grant, CLI syntax or live-verifier ABI change.

The first combined regression packet exceeded 240 seconds and was split
without dropping its cases. The new origin/retained/custody controls and
existing policy/revocation refusals pass together in 96.63 seconds. Application
mutation/cache-refusal and retry pass in 72.47 seconds; the POSIX mode control
is explicitly skipped on Windows. The real independent runtime and immutable
reuse control passes separately in 114.22 seconds. Both original default
source-lock cases also pass. All packets settle their owned sandbox and
environment lease. The mutation test now targets the application explicitly:
valid library wheels may already be cached before its refused build.

Current-head immutable unit qualification, full native publication and
independence, hosted platform evidence and all remaining parent gates stay
open. No operation or aggregate limit is raised, and ordinary enablement and
rollout remain unchanged.

### 2026-11-05 - Settle validation replies on dispatcher cancellation

The scoped scheduling review found that interruption after dequeuing a
validation request could leave its worker waiting on an unacknowledged reply
while executor shutdown waited for that worker. The caller now tracks replies
before enqueueing, refuses outstanding requests before shutdown, and rejects
later validation against the recorded failure. All started work still joins
before source/tooling custody closes; no later library starts after failure.

Four focused success/refusal/cancellation controls pass in 10.08 seconds.
The actual optional Windows workflow passes all five controls in 64.63 seconds,
including four real backend processes entering the barrier and a separate
interrupt immediately after dequeueing with four validation requests pending.
The exact sandbox and environment lease settle. Required source lint passes.
The same optional packet remains 240 seconds on Windows and Linux; hosted
Linux execution is still owed.

The canonical unit timeout is separate: bounded diagnostics stop during test
execution, before coverage reporting. A complete noncertifying covered
diagnostic passes all 4,146 assertions in 223.891 seconds, but the immutable
packet still lacks current-head qualification within 300 seconds. Changing
only the temporary base does not resolve that discrepancy. Unit qualification,
whole-consumer publication/independence and all remaining parent gates stay
open; no operation, suite or whole-consumer deadline is raised.

### 2026-11-05 - Overlap bounded libraries without widening the consumer budget

The combined upstream tree passes all 4,146 admitted units with coverage under
the unchanged 300-second bound. Its exact three-file packet verifies against
the source and manifest. This proof precedes the scheduling change below and
does not qualify the new head automatically.

The real consumer still exhausts its 900-second aggregate envelope after
fifteen library wheels, while entering the application build. Every completed
wheel remains below its 30-second ceiling; publication and fresh-runtime
independence are not reached. The observed children and exact sandbox settle,
and the native execution queue remains unchanged. No deadline is raised.

The exact offline source-profile lane now overlaps at most four independent
library builds. Fresh cache-publication validation stays on the calling thread,
the application remains serial after library settlement, and failure stops new
starts while joining all started work before releasing source/tooling custody.
Associated-wheel and ordinary non-offline paths retain serial refusal and
collision handling. A controlled native witness passes in 85.25 seconds:
five libraries exercise the four-build cap, then the serial application, and
the complete exact source profile verifies. A frozen-root field mismatch was
caught and corrected before backend work in the first attempt.

The stronger checked-in Windows packet also passes all four controls in
66.40 seconds, with confirmed sandbox cleanup. Its barrier executes inside the
actual library backend processes, rather than only their calling threads:
four backends must enter before any can continue. The application starts after
all five libraries settle. The fixture's initial incorrect `pathlib` spelling
was exposed by retaining the original backend stderr and corrected to its
existing `Path` import; neither fix changes runtime code or deadlines.

The new real-thread controls have a separate 240-second optional Linux/Windows
packet; they do not enter or weaken the unit-only effect boundary. Current-head
unit proof, whole-consumer publication/independence, hosted execution, ordinary
enablement and the remaining parent Plan/Validation gates stay open.

### 2026-11-05 - Remove measured unit-runner and static-admission repetition

The immutable 3,879-unit packet first exposed stale actor-boundary fixtures for
the explicit redirect-policy keyword and extracted wheel-validation owner.
A complete actor-guarded diagnostic collected all remaining failures in one
bounded pass; the 116 affected controls then passed after their fixtures were
retargeted without bypassing the legacy promotion API. A subsequent immutable
coverage run passed assertions through approximately 90 percent before the
unchanged 300-second wall bound stopped it. That is not a successful packet.

A separately bounded 256-case profile found 128,198 native `stat` calls; static
build admission spent 7.484 seconds checking trusted-tool shadows. A focused
regression recorded 3,724 existence/link probes for one clean minimal project.
Admission now inventories current directory entries and applies the same
filesystem existence/link checks only to possible reserved names. Case folding
is a conservative prefilter, not an assumption about filesystem case semantics.
The seven new controls retain module, package, extension, dangling-link and
native case behavior, reject an unreadable directory and detect new shadows
on the next call. The clean fixture needs at most eight probes.

The same 256-case profile's test-call time fell from 11.710 to 5.623 seconds
(total profiled execution 20.677 to 15.741 seconds). These are small-sample
component observations, not a completed full-budget qualification. The unit
actor observer also now resolves a low-level open once and binds its actual
path spelling once for that operation, retaining fresh descriptor resolution
on later opens and all refusal/cleanup checks. All 92 affected admission/effect
controls pass. The positive inventory grows to 3,886 nodes; the source and
coverage inventories and the 300-second limit remain unchanged.

No whole-suite or native-operation deadline is increased, no source/trust/TLS
facts are cached, and full native publication/independence and the remaining
parent validation gates remain open.

### 2026-11-05 - Keep native work moving through bounded component diagnosis

A fresh execution-queue observation confirmed that earlier maintenance had
completed. The independently bounded main-wheel diagnostic then passed Git
preparation and acquisition preparation, but its build packet exhausted setup
time before any backend call. That is not evidence that an individual wheel
build exceeded its 30-second ceiling.

The existing full consumer witness subsequently reached fifteen successful
library builds and the final application-wheel entry, but cumulative setup and
verification exhausted its unchanged 900-second envelope before publication.
The source origin took 71.697 seconds, initial tooling 111.909 seconds and source
locking 78.037 seconds. Repeated source checks took 8.503-12.481 seconds;
library builds took 5.547-11.657 seconds. Final application-wheel timing,
publication and runtime independence remain unqualified. The disposable scope
and its known children were independently confirmed gone. No timeout or native
operation limit was increased.

Component measurements rejected a proposed directory-enumeration change because
its paired timings were mixed. A smaller tooling-fingerprint change retained
identical fresh hashes while reducing paired serial reads from 0.267/0.151 seconds
to 0.074/0.071 seconds with four readers. This is a small-sample component result,
not an end-to-end speed claim. The implementation uses the existing bounded
reader owner, preserves count/byte limits and checks selected file sizes again;
all protected reads settle on success or failure. No TLS, source or trust facts
are cached and no source, policy or interpreter probe is removed.

The two event-gated reader cases pass in the original early-policy packet, and
61 byte/workflow controls confirm exact packet coverage with unchanged bounds.
A nested diagnostic path exceeded native Git's working-directory handling;
the same packet passes with short framework-owned temporary paths. Experimental
Git argument/working-directory workarounds were rejected and removed rather
than changing the product around that diagnostic layout.
The separate scoped integration review found no high-confidence correctness
bugs, but does not replace the outstanding native consumer proof. This effort
and its remaining Plan and Validation Plan remain Active.

### 2026-11-04 - Refresh source admission without relaxing loader or time bounds

The static release-helper audit found that the extracted bundle validator still
configured a dynamically loaded builder by changing its module globals. The
existing loader correctly refused that mutation. Candidate source resolution
and payload hashing now accept an explicit root; bundle validation binds those
calls to its candidate without executing candidate code or changing the trusted
builder's namespace. The loader guard itself is unchanged.

Two focused regressions passed, followed by a separate **25-case** compatibility
packet covering plugin, core and standalone source bindings. The release-helper
packet passed **351 controls** after restoring its missing test-only coverage
dependency and updating a stale Git-process fixture for the already-strengthened
history reader. These packets retained independent **120-second** bounds and
settled their disposable scopes normally. The fixture now checks the existing
long-path/no-replace options, private index and 30-second process limit rather
than expecting the superseded Git argv.

The unit manifest now binds **541 canonical Git-blob sources** and **227
coverage targets**, including the extracted bundle validator, promotion-history
reader and shared error types. Its **3,879 nodes** and **300-second** whole-packet
bound remain unchanged. Exact collection passed under the existing actor guard
with no prohibited effects; this is not a successful execution/coverage proof
packet. All current Python files have a declared typecheck owner. The changed
strict installation-context scope passes MyPy for both Linux and Windows;
pending scopes are not thereby qualified. All **196** changed Python files pass
the existing Ruff checks. The install-contract gate passes for the declared
runtime plugins after the owning footprint generator refreshed MCP's two
producer digests without changing contract revision or semantics.

Concurrent native maintenance remains active, so no additional full native
build/publication witness was attempted. The final main-wheel build tail,
publication, runtime independence and the remaining parent validation gates are
still unresolved. Ordinary entrypoints and manifest enablement remain off.

### 2026-11-04 - Promotion-history reads retain native long-path support

- The next unchanged-budget native witness stopped on a source-history
  refusal after 233.19 seconds, not on a timeout. Origin acquisition took
  40.43 seconds, tooling readiness 81.28 seconds and seed retention 10.47
  seconds; parent-seed checks took 4.72-5.63 seconds. These observations
  do not isolate optimization gains from the changed temporary volume.
  The native queue was unchanged and idle across the run, and the runner
  removed its exact sandbox. Publication and final independence were not reached.
- A single 4.73-second regression reproduced the same refusal with real
  acquired Git objects beyond the legacy Windows path limit. Acquisition
  already uses invocation-local `core.longpaths=true`; the independent
  promotion-history reader lacked that setting. Added it to that reader
  without changing global Git configuration, history/object selection,
  environment isolation or operation deadlines.
- All 16 promotion-identity controls pass, including the native long-path
  regression, in 33.13 seconds under a 120-second packet. Fast lint passed.
  This fixes the isolated path-handling defect; full native qualification
  and every remaining parent gate are still open.
- The subsequent native witness passed promotion-history discovery and
  source-lock capture, then built fifteen first-party wheels in 4.83-7.84
  seconds each. The following build hit its unchanged 30-second guard;
  the run ended after 644.52 seconds including preparation and cleanup,
  before publication. Observed composed source checks took 8.59-11.15
  seconds, below their unchanged 30-second limit. The queue audit was
  identical and idle before and after this run.
- A smaller, data-only diagnostic used the actual acquisition, native-feed
  and tooling owners but selected only the main package and stopped before
  runtime admission. That build passed in 17.30 seconds; its 300-second
  packet passed in 131.15 seconds after a separate bounded source-preparation
  packet. This does not resolve the full-run build timeout or prove cold
  bootstrap, a complete closure, publication or final independence.
  Later timing attempts failed during preparation; a subsequent queue audit
  detected newly active update work overlapping the latest attempts.
  Those nonpasses do not qualify performance. Heavy qualification is held
  while that existing update owner is active; no timeout or host policy changed.

### 2026-11-04 - Frozen snapshot writes overlap after the complete baseline

- Alternating data-only comparisons of the actual 2,134-file, approximately
  32.8 MB graph measured serial snapshot writes at 8.30/8.83 seconds versus
  2.04/2.23 seconds with four bounded writers. Each pass reread the retained
  byte buffer and preserved file modes, ordered caller progress and the full
  source/frozen digests. This is component evidence, not origin approval.
- Applied the bounded writer window only after the complete initial byte
  snapshot. Buffer reads stay on the caller; source file-set and content
  checks remain independent afterward. Every writer settles before the
  byte buffer closes or a failed destination is removed. New event-gated
  success/failure cases cover overlap and cleanup, alongside the existing
  baseline, corruption, mutation, spill and partial-buffer checks.
  The focused freeze packet passed 25 tests in 32.52 seconds within its
  unchanged 180-second limit; source synchronization and fast lint passed.
- A prior diagnostic completed its measured copy work but failed while
  pytest wrote its cache on an exhausted source volume. That run remains
  a nonpass. The subsequent qualification used operator-selected temporary
  storage with unchanged time limits, verified cleanup and no global setting
  or installed-runtime change. Full native and parent completion gates remain
  open.

### 2026-11-04 - Retained content reads use a bounded sliding window

- Alternating data-only comparisons of the actual 2,134-file source graph
  checked 4,268 original/retained file reads on every pass. Existing batch
  reads took 2.77/2.41 seconds versus 1.79/1.85 seconds with a four-reader
  sliding window, with identical ordered results and caller-owned progress.
  Every byte was freshly read and every worker settled before return.
- Applied the measured change to the canonical retained-content helper and
  synchronized twelve source copies, without changing installed runtimes.
  The new event-gated regression rejects the former batch barrier. Existing
  cancellation, ordered-failure, enumeration, progress and bounded-work
  contracts remain covered. Two integration cases now exercise real
  construction hashing instead of a stale mock that omitted per-file hashes.
  The reader/source-sync packet passed 156 tests with three platform skips
  in 120.08 seconds under its unchanged 180-second limit; lint passed.
- The actual retained-configuration diagnostic passed in 119.27 seconds
  under its unchanged 300-second packet and 210-second internal deadline.
  Capture took 54.08 seconds, including 16.48 seconds comparing paired
  contents and 11.08 seconds copying. Subsequent configuration checks took
  4.15-4.51 seconds. These are small, I/O-variable component measurements,
  not authenticated origin approval, tail-latency or publication evidence.
  All source pins, fresh-byte checks, feed policy and 30-second guards remain
  intact. Full native qualification and every remaining parent gate stay open.

### 2026-11-04 - Source verification overlaps reads without batch barriers

- The real-origin diagnostic acquired and checked the selected commit, but
  did not reach a ready seed/private-pipe round trip within its unchanged
  diagnostic deadline. Subsequent setup attempts also hit bounded file-copy
  and staging limits. These are nonpasses, not authenticated-composition or
  publication evidence; no aggregate or constituent timeout was increased.
- A smaller configuration profile identified repeated path-label computation
  and batch barriers in the existing four-reader fingerprint loop. A
  separately tested sliding window computes labels once per call, preserves
  the ordered length-framed digest, and still rereads every byte. It adds no
  subprocess, network access, persistent content cache or trust-fact reuse.
- Alternating comparisons read the same 2,134 files and approximately
  32.8 MB on every pass with identical digests: the existing hash loop took
  2.17/1.93 seconds and the candidate took 1.36/1.44 seconds. In the actual
  retained configuration callback, existing checks took 4.29/4.54 seconds
  versus 3.42/3.86 seconds with the candidate. These small samples demonstrate
  component savings, not tail-latency or full native qualification.
- Applied the equivalent loop to the canonical runtime and synchronized its
  fifteen source copies. A focused event-gated regression proves that a
  following read can start before an earlier batch's slow final read returns,
  while preserving framing, one label calculation and one fresh read per file.
  The fingerprint/shipped-CLI packet passed 41 tests with one platform skip;
  source-sync tests passed 113 with one skip. Lint and source synchronization
  checks passed. Each packet retained its own finite limit and settled cleanup.
  The broader fingerprint contract packet also passed 33 tests with two
  platform skips, covering symlinks, ordering, failures and current-byte reads.
- The source pins, source-hash format, feed/certificate handling, interpreter
  checks and 30-second verification guards remain unchanged. Authenticated
  parent/seed composition, native publication and post-tooling independence
  remain open; no parent Plan or Validation Plan item is closed by this
  optimization.
- The subsequent exact native witness exhausted its original 900-second
  aggregate limit before publication (928.25 seconds including preparation
  and cleanup). It measured origin acquisition at 172.56 seconds, seed/tooling
  readiness at 156.57 seconds, source-lock readiness at 78.49 seconds and two
  retention stages at 34.97/42.14 seconds. Parent-seed checks usually took
  6.58-9.27 seconds; one took 24.44 seconds. Observed composed source checks
  took 14.37-19.20 seconds, below the unchanged 30-second guard, but the
  witness stopped during the third wheel build. The native update queue was
  identical and idle before and after; no update overlap is established.
  This remains a nonpass. Measure remaining retained-input/preparation work
  next rather than enlarging the aggregate budget.
- A bounded configuration-capture profile subsequently passed in 192.56
  seconds. Capture itself took 62.29 seconds: retained UV input setup
  accounted for 38.30 seconds, including 16.50 seconds copying and
  18.99 seconds comparing original/retained file contents. Those paired
  comparisons still use four-at-a-time batch barriers; compare a bounded
  sliding window there before changing that helper. This is diagnostic
  component evidence, not origin approval or full installation qualification.

### 2026-11-04 - Native verification timeout isolated from outer suite budget

- Prepared and collected the exact full native witness in a separate
  300-second packet. Its subsequent invocation retained the existing
  900-second envelope and constituent operation guards. The native update
  queue was unchanged before and after the run; no host-state drift was
  reported.
- The run failed after three wheel builds at the source candidate's
  30-second verification guard, not at the aggregate limit. Earlier composed
  checks took 9.5, 10.4 and 12.1 seconds. Failure was observed during the
  retained fingerprint's progress check, but that does not attribute the
  entire elapsed time to hashing: live selection/parent checks run first.
  Publication and post-tooling independence remain unproved.
- A separate data-only diagnostic froze the actual seventeen-project source
  graph, then read all 2,134 files and approximately 32.8 MB on each of eight
  checks. Discovery, enumeration and hashing stayed between 1.7 and 2.3
  seconds with unchanged identities. This is a source-scan component result,
  not the full authenticated callback chain.
- A separately materialized configuration diagnostic retained its original
  source pin, real native settings, credentials and OS trust handling.
  Four complete checks took 4.0-5.7 seconds; source pins took 1.8-2.6
  seconds, retained fingerprints 1.5-2.1 seconds, and native configuration
  0.37-0.56 seconds. TLS-context construction took less than 0.1 second
  per call. Its selected test provenance is not origin approval.
- These component results do not reproduce the composed timeout or justify
  changing the hashing algorithm, caching trust facts, dropping a source pin
  or increasing a deadline. The authenticated parent/seed verifier composition
  remains the next bounded diagnostic.

### 2026-11-04 - Bounded packets qualified; slower probe wrapper removed

- After fresh read-only queue checks found no active update requests, the ten
  independent seed packets covered all nineteen cases: seventeen passed and
  two skipped for their actual POSIX-only or explicit native-feed opt-in
  conditions. Every executed packet confirmed contained cleanup. No item or
  packet deadline increased.
- The real health/reuse packet exposed Windows error 206 in the proposed
  nested probe wrapper's long executable path. A separate actual interpreter
  regression reproduced the failure, and explicit native application handling
  fixed it. A refusal-test spy also needed to distinguish the permitted stdlib
  interpreter probe from forbidden package resolution; the real probe still
  runs, and unadmitted resolver or HTTP work remains forbidden.
- Alternating native measurements then rejected the wrapper itself: separate
  owned probes had a 0.498-second median, versus 0.550 seconds for the nested
  wrapper, with both modes executing the same two real interpreters. Removed
  the slower nested wrapper rather than retaining complexity based on process
  counts. Both original and installed probes use their established owned
  runner and share one absolute 30-second deadline; no facts are reused.
- The final simpler path passed six actual Python 3.14 probe controls,
  including long paths and second-probe descendant settlement. Real cold
  construction, reuse and both target-drift checks passed again in 67 seconds
  under the unchanged 100-second item limit. Five actual collection/workflow
  controls also passed. All twelve declared Python installer copies are
  synchronized with the canonical helper.
- These are bounded seed and workflow proofs, not full source/artifact
  publication, hosted-lane or installed-rollout qualification. Those gates and
  the parent effort remain open.

### 2026-11-04 - Acceptance suites split into independently bounded packets

- Replaced the combined seed acceptance run with ten disjoint packets on
  Linux and Windows. Each has its own contained process tree, temporary roots,
  settled cleanup and duration report; wall limits range from 60 to 300
  seconds. Existing 100-second seed items and 15-second probe controls remain
  unchanged, and the workflow explicitly prepares their timeout plugin.
- Split the retained dependency-compile lane's five modules into five separate
  300-second packets, preserving the previous keyword selection. Both matrices
  keep their existing six-minute job ceiling and report failures independently.
  No native operation or full-publication deadline increased.
- Five focused workflow controls passed in 3.2 seconds. They collect the real
  test cases to check exhaustive, duplicate-free partitioning and execute the
  workflow bodies against recorded workloads to check isolation, bounds and
  cleanup. The actual workflow probe body then passed all five selected
  native controls in 6.7 seconds and confirmed both inner and enclosing cleanup.
- Feed/build packets and hosted workflow execution remain pending; this local
  check does not claim their success. Separate planning and source-lock
  scenarios remain stage proofs, not a substitute for the full publication
  witness. The effort and its remaining validation gates stay open.

### 2026-11-04 - Paired seed probes retain independent facts and a shared bound

- Readiness previously opened two separate owned scopes to execute the
  original and installed interpreters. It now executes both real interpreters
  inside one existing owned scope, under one absolute deadline clipped to
  30 seconds. Neither target facts nor source verification are cached.
  Source, policy, environment, interpreter-byte, helper-byte, feed and retained
  input checks remain live; standalone verification still probes its original
  interpreter.
- Five focused controls passed under each prepared Python 3.11 and 3.14
  environment in separate 60-second packets, taking 10.2 and 10.5 seconds.
  They cover both actual interpreter executions, one owned scope, isolated
  environments, partial-probe refusal and actual Windows descendant settlement
  when the second probe times out. Both packets confirmed normal cleanup;
  focused lint and whitespace checks passed.
- The real seed reuse control now also exercises changed target facts from
  either interpreter through `ReadySeed.verify()`. That feed/construction
  packet has not yet been rerun. Heavy qualification remains paused pending
  confirmation that concurrent host maintenance has settled. No end-to-end
  saving or full publication success is claimed, and no completion item closed.

### 2026-11-04 - Wheel staging optimized without a larger build budget

- Selected optimization rather than a larger application-operation allowance.
  The application and library builds retain their 30-second guards; the
  explicit full witness retains its existing 900-second outer envelope.
- Modern backend wheel staging can link already generated build output into
  its disposable staging tree, with the backend's ordinary copy fallback.
  Source inputs never become installation hard links. Ordinary installation,
  namespace exclusions, dry runs, resolved foreign/traversal outputs and older
  backends retain standard behavior; the wheel-only scope clears on errors.
- Resource collection previously repeated the same ancestor walks for each
  asset. It now validates each ancestor once within that collection and rechecks
  its identity after reading. Every file remains individually validated and read;
  no source-byte or cross-build provenance cache was introduced. A directory
  replacement during collection refuses before emitting resources.
- Eleven focused controls passed in 4.5 seconds, including actual native
  linking, forced copy fallback and ordinary-copy behavior. A temporary
  parallel-resource-write experiment did not demonstrate improvement and was
  removed. The canonical generator and its audit pass.
- The uninstrumented application-only qualification used actual governed
  consumer-admitted Packaging and Setuptools with the exact owned build path.
  Requirement validation, build and child settlement completed in 29.6 seconds
  under the unchanged 30-second guard. All 442 operational resources, source
  immutability and wheel RECORD checks passed. This is one bounded sample, not
  tail-latency or full-caller qualification.
- Actual Manager and Worktrees wheel/sdist/rebuilt-wheel/installed-resource
  round trips passed two cases in 225 seconds under a separate 300-second
  packet. Native full source/artifact publication and post-tooling health
  remain unproved; no ordinary path was enabled and no installation deployed.
- The subsequent full witness still exhausted its unchanged 900-second
  aggregate envelope during the first-party loop, before application publication.
  Its containment audit also observed a persistent machine-environment PATH
  change. The audit retains changed names, not durable before/after values;
  the registry audit log was unavailable to the current reader. Attribution is
  therefore unknown, no rollback was attempted, and this run is not credited as
  qualification or as evidence that the staging fix caused the host-state drift.

### 2026-11-03 - Source-build cost isolated under constituent deadlines

- After catalogue acquisition succeeded, the full witness still exhausted its
  existing 900-second aggregate envelope. A separate actual long-path marker
  probe reproduced Windows error 206; explicit native executable handling fixed
  that probe without changing interpreter selection. Missing executable paths
  retain ordinary subprocess failure behavior.
- The two-project authenticated source-build/reuse control passed in 108 seconds
  under its existing 120-second operation deadline. Profiling that same control
  exhausted the deadline rather than receiving more time: 16 owned child calls
  accounted for 51 seconds, and two wheel builds used six child calls including
  separate marker queries. Owned requirement validation now obtains the actual
  interpreter's marker facts in its existing validation child. Nineteen focused
  requirement/query cases passed in 4.7 seconds, and the actual source-build/reuse
  plus long-path controls passed in a separate bounded packet.
- Added a 300-second source-stage deadline and 30-second marker-query/per-wheel
  build ceilings inside the unchanged full-witness envelope. The diagnostic
  captured native lock selection in 74 seconds, individual builds in 3-8 seconds
  and recursively repeated whole-source checks in 12-17 seconds. The source-stage
  deadline refused after three builds; publication and final-runtime independence
  did not pass. This was measurable repeated work, not evidence of a stuck build.
- Flattened the composed source verifier: the replacement candidate performs its
  requirement/fingerprint checks once, while retaining the original configuration
  callback, live authentication and revocation checks. The real source-build/reuse
  control passed in 72 seconds and asserts that whole-source verification never
  nests recursively. Separate compact-source mutation and policy-revocation
  refusals passed in 85 seconds; the Windows permission-only case is a skip.
- These are local bounded controls, not full source/artifact publication,
  post-tooling health, hosted-platform qualification, ordinary-path enablement or
  rollout. Those original Plan and Validation items remain open. No aggregate
  timeout or installed policy was widened.
- Coalesced adjacent pre-wheel source scans into the initial build-loop check.
  Every newly constructed wheel still checks compact bytes, live configuration,
  authentication and revocation before entering the cache, and complete-closure
  checks remain before and after consumption. The real build/reuse, compact-body
  mutation/retry and policy-revocation packet passed three cases in 167 seconds
  under its 180-second bound; the permission-only Windows case remains skipped.
- The same 300-second source-lifetime diagnostic subsequently reached seven
  builds rather than three; single, nonrecursive source checks still took
  approximately 12 seconds. An isolated actual frozen-graph control measured
  2,134 files and 4.8 seconds per fingerprint, without feed/bootstrap work or
  subprocesses. Retained-source custody spans construction and final health,
  not just acquisition. The final explicit witness therefore uses the unchanged
  900-second outer envelope, 30-second per-build/query/source-check guards and
  the separate 300-second planning/lock packets, rather than confusing the
  diagnostic lifetime cap with an acquisition-stage contract. Publication
  remains unproved pending that complete result.
- The operation-bounded witness reached eleven builds, then refused a source
  check taking 41 seconds against its 30-second allowance. Removed another
  duplicate retained-tree scan by separating configuration selection checks
  from the candidate's retained-byte check; standalone configuration consumption
  still validates both. File/directory progress also observes the scan deadline.
  Six actual lock/integrity/deadline cases passed in eight seconds and assert
  exactly one retained scan per verification. Native build/reuse plus all 47
  existing reuse controls passed in 80 seconds; a separate current-policy
  revocation check passed in 41 seconds. No full-publication success is claimed.
- The next unchanged-envelope witness completed fifteen library builds and hit
  the 30-second limit while building the application package. An isolated
  copied-payload probe reproduced that application timeout with actual governed
  consumer-admitted Packaging and Setuptools, without repeating cold full-caller
  bootstrap. Captured backend progress shows ordinary files being copied from
  `build/lib` into wheel staging, not a blocked metadata query. This diagnostic
  is not source/artifact publication proof. A separate producer-toolchain probe
  correctly refused its absent explicit trust policy; no trust exception,
  public-feed substitution or installed policy change was introduced.

### 2026-11-03 - Catalogue refusal isolated without another long qualification

- With verification framing fixed, the full witness progressed into real
  governed-wheel acquisition and failed an explicit catalogue candidate bound,
  rather than stalling in planning. Publication and final-runtime independence
  remain unproved.
- A separately bounded metadata-only diagnostic distinguished well-formed
  multi-version catalogue history from malformed rows, without constructing
  runtimes or downloading candidate wheels. Calibrated only the disposable
  full-witness fixture to 4,096 entries; no timeout, byte, request, redirect,
  production caller or installed-policy setting changed.
- JSON catalogue budget errors now identify the project and observed/allowed
  counts; malformed rows have a distinct refusal. Both controlled TLS refusal
  cases and the configured-feed metadata preflight passed in a seven-second
  packet. Actual installation still requires all existing exact-file, seasoning,
  revocation, source and live-publication checks.

### 2026-11-03 - Isolated verification-channel deadlock and probe bounds

- The single full-caller qualification still did not complete within its
  900-second aggregate envelope. No larger timeout was granted or implemented,
  and publication/final-runtime independence remain unproved.
- Separated actual source-bound planning from bootstrap/publication. Direct
  planning completed in 13 seconds, while the borrowed-origin variant stalled
  under its 300-second bound. A three-second real pipe regression reproduced
  loss of a partially read request when a 100 ms idle poll expired; the owner
  then discarded the remaining fragment and the child waited for its reply.
- Fixed the idle/frame distinction without changing wire ABI or authority:
  the idle budget applies only before the first byte; an in-progress frame
  uses the existing invocation deadline. Windows pipe bindings are prepared
  once per frame read, not per byte. All 10 native verification controls passed
  in 2.8 seconds; the new regression completed in 0.39 seconds. The actual
  borrowed source-bound planner then passed under its unchanged 300-second
  packet bound, with planning completing in 38 seconds.
- Interpreter probes also used the entire remaining integration deadline.
  Added a separate 30-second ceiling and the existing owned-child runner.
  A deliberately stalled actual probe and Windows descendant settled in
  approximately two seconds. Normal cold/reuse seed behavior and the copied
  stdlib bootstrap/borrow/revocation witness passed in separate 120-second
  packets. Current canonical seed copies were regenerated; no runtime deployed.
- Removed a redundant fixture history query: expected Dev identity now comes
  independently from the commit created by the fixture, rather than asking
  the production history reader to calculate its own expected result. The
  shared layout suppresses environment values from fixture representations.
  Full publication, post-tooling independence and the broader Plan/Validation
  items remain open.

### 2026-11-03 - Bounded native qualification and feed-directed locations

- Added default-off, owner-bound `allowFeedRedirects` selection for captured
  governed feeds. It covers HTTPS metadata redirects and selected file
  locations/redirects, enters policy identity, and preserves credential-origin
  isolation, exact SHA-256, seasoning, revocations and existing acquisition
  limits. Only the disposable full-caller fixture enables it. Acquisition,
  configuration and owner-policy packets passed 164 checks; installation policy
  copies were synchronized, not deployed.
- The full native witness remains unqualified. Earlier 300-second attempts
  measured approximately 100 seconds for origin acquisition/preparation and
  125-143 seconds for restricted tooling bootstrap before semantic construction.
  A separately opted-in 900-second disposable witness exposed a real Windows
  long-path interpreter launch failure, then a native multi-wheel reader
  mismatch. Neither run proved publication or final-runtime independence.
- Fixed interpreter executable normalization without changing captured argv or
  target policy. Three small source-lock checks passed in 5 seconds, including
  a real interpreter beyond the ordinary Windows path limit. Native build-union
  locks now use the existing supported-tag ranking while ordinary remote locks
  keep exact-wheel defaults; both real multi-wheel selection/tie controls passed
  in a 29-second packet, and 26 strict/malformed controls passed in
  17 seconds.
- Kept regression packets separate and bounded rather than increasing their
  total budget: source authentication passed 17 checks in 116 seconds under a
  180-second cap; cold seed/first touch, settings-only capture, revocation and
  live refusal passed in 68, 81, 33 and 76 seconds under individual 120-second
  packet caps. Seed tests additionally have 100-second per-item timeouts.
  Controller profiling of one cold/reuse seed check attributed 46 launches to
  feed-settings rechecks and 22 to interpreter checks. Those costs remain
  visible; no verification guard was removed to improve timing.
- Extracted the full witness's promoted-source layout into a shared fixture
  and added a source-lock-only qualification. The actual complete native
  consumer's source and configured-feed union lock passed in 289 seconds under
  the ordinary 300-second bound, including post-capture verification. This
  does not qualify discovery/bootstrap/publication or final-runtime independence.
  Synchronized 60 declared installer-helper copies and verified the generation
  check; no installed runtime was changed.
- Ordinary entrypoints remain disabled. Full native source/artifact publication,
  post-tooling independence, rollback, hosted parity, production-feed behavior,
  retention/offline recovery, savings and installed rollout remain open.

### 2026-11-03 - Artifact composition and real native qualification gaps

- Added retained artifact composition: actual attested subject and bundle,
  acquired promotion history, canonical source binding, first-party bytes from
  the bundle, and only the remaining exact dependencies from the current
  governed feed. The combined whole-profile snapshot retains live source,
  policy, feed, byte and revocation checks through consumption.
- Actual acquired-source controls passed all 17 authentication cases.
  Updated mixed/first-party-only composition and copied-toolkit controls passed
  three focused cases, including exact third-party-only requests and refusal
  after source, feed or custody changes.
- Native artifact association now carries mode through the existing governance
  handover and requires a live verifier. Source fallback may remain disabled;
  managed publication retains its independent authority. All 144
  non-construction native installer cases passed; seven real cases were
  excluded from that result.
- A new full native source-caller qualification attempt exposed fixture gaps
  first, then two real compatibility gaps. Repeated optional/conditional local
  mappings now require independent unconditional reachability from the actual
  input roots; inactive/context-only ambiguity controls remain intact.
  Native seed witnesses accept valid auxiliary MD5 metadata only alongside
  required SHA-256. Full compile/seed controls and an explicitly enabled
  configured-feed witness passed 120 cases in 34.19 seconds with normal cleanup.
- The complete caller subsequently reached actual wheel acquisition and refused
  a download-origin transition absent from the disposable installation policy.
  That is not successful seed construction, native publication or interpreter
  independence. Redirect-policy composition and the complete consumer proof
  remain open; the original 300-second bound and operation limits are unchanged.
- The ordinary entrypoint, manifest enablement, installed runtime and rollout
  policy remain unchanged. Artifact-mode real publication, mid-copy rollback
  and every remaining Plan/Validation item remain open; no completion box changed.

### 2026-11-03 - Native admission association and artifact-feed lifetime

- Source/wheel association now precedes native publication governance.
  Explicit standalone profile-aware policy requires both its matching current
  owner policy and live input verification; policy facts alone refuse.
  Managed installation still requires its independent management lifecycle.
- Added a qualification-only native admission API. Its original process holds
  source acquisition and the admitted seed while a semantic child borrows the
  original origin, performs real planning, and passes source-built inputs to
  native installation under another live verifier. The ordinary entrypoint
  and manifest remain unchanged; selected artifact mode explicitly refuses
  rather than silently falling back. Full semantic/native construction and
  final-interpreter independence are not yet qualified.
- All 124 non-construction native installer compatibility cases passed in
  56.67 seconds (140.28 including managed-runner preparation and cleanup);
  seven real-construction cases were excluded, not reported as passes.
  Focused actual-policy checks passed 21 cases, and touched native files
  passed focused lint.
- Artifact feed capture now retains a real verification callback across its
  context. It checks actual installation policy, original UV configuration
  and held native settings without package resolution, using the same fixed
  evaluation instant. Verification after context exit refuses.
- A new original-configuration mutation test initially failed: re-probing
  only the immutable retained copy could not detect that change. The fix
  reuses UV's existing preflight on the original invocation as well. Focused
  controls then passed five cases; all 57 feed compatibility cases passed in
  134.39 seconds with normal owned cleanup and the unchanged 300-second bound.
- Artifact first-party/third-party composition, artifact-mode native
  association, actual semantic caller qualification, mid-copy rollback and
  the broader Plan and Validation Plan remain open. No completion box changed;
  no installed runtime, ordinary manifest or rollout policy changed.

### 2026-11-03 - Canonical artifact validation and real discovered planning

- Moved the canonical read-only bundle, wheel, manifest and source validators
  into a toolkit-safe owner, preserving promotion's public validation API.
  Isolated source hashing loads only the canonical bundled builder; fetched
  tooling and promotion/publishing adapters are not admission dependencies.
- Discovery now checks the selected bundle's attestation, actual source closure
  and raw manifest digest before profile association. The planner follows the
  retained acquisition's real Main history, supplies actual release/artifact
  facts to existing policy selection, and keeps origin verification live.
  Available artifacts are not erased when profiles are absent; conflicting
  asset, manifest, version, source or profile evidence refuses.
- All 192 existing promotion compatibility cases passed across bounded packets;
  the packet counts were 89 including the new copied-toolkit proof, 98 and eight
  with two existing cases overlapping. Their durations were 105.99, 241.31 and
  58.74 seconds, each with normal owned cleanup and the unchanged 300-second
  limit. The earlier combined run hit that limit after 128 tests and remains
  a nonpass, not a full-suite result.
- A 31-case real-origin discovery/planner and existing policy packet passed in
  31.16 seconds. It selected the actual artifact profile, distinguished genuine
  profile/channel absence, and rejected permission failure and a forged manifest
  binding. All 32 touched Python files passed focused lint; staged and unstaged
  whitespace checks passed.
- Generated-toolkit SDK and complete release-binding compatibility passed 50
  cases in 67.07 seconds with normal owned cleanup; one native POSIX adapter
  case was skipped on Windows and is not POSIX qualification.
- This is not ordinary consumer enablement or native publication proof.
  The admitted semantic worker, final target independence, artifact-mode native
  association, current input checks through publication, mid-copy rollback and
  the broader Plan and Validation Plan remain open. No completion box changed.

### 2026-11-03 - Live verifier across the existing native publication handover

- Extended the existing candidate-owned handover with an optional finite live
  verifier. The original caller retains the actual callback and services fixed
  requests through private inherited pipes while awaiting the candidate.
  Existing governance JSON carries its contract; no listener, daemon, new
  source resolver or approval store is introduced.
- Source declares its supported verifier ABI. Unsupported source refuses before
  construction. Helper inventory preparation remains read-only and cannot
  acquire publication custody; actual helper copying remains candidate-owned
  and uses the live check. The default unguarded prepared-input route retains
  its prior contract and is not ordinary consumer enablement.
- Local native transport controls passed 9 cases; the coupled
  governance/publication/compatibility packet passed 43 cases. The new real
  candidate packet then constructed and published a complete private runtime
  and rejected a second attempt in the actual candidate interpreter, preserving
  incumbent selectors and manifest bytes. It passed in 193.17 seconds,
  271.77 seconds including preparation and cleanup, within the original
  300-second aggregate bound.
- Its first silent attempt exceeded that same aggregate bound and remains a
  nonpass. Added streamed lifecycle phases before the diagnostic rerun; no
  timeout was widened. Native-extension lint and module-size guards passed.
  Complete source/feed callback composition, mid-copy rollback, monitor
  transitions, hosted qualification and the real ordinary caller remain open.

### 2026-11-03 - Current feed verification and live origin borrowing

- Preserved the native source configuration's verifier in the yielded source
  lock. Source construction now invokes that original verifier before tools
  construction and through runtime consumption, rather than relying on an
  eventual outer-context check.
- Actual certificate-mutation controls exposed an additional stale-projection
  gap: some UV versions embed selected certificate bytes in their first settings
  output. The shared stdlib feed owner now rechecks only the exact held
  compiler's `--show-settings` projection, with its original environment,
  working directory and deadline. It compares current acquisition policy with
  the held projection and performs no dependency resolution or backend work.
  The restricted Packaging seed uses this same mechanism, including when its
  owner supplies an acquisition origin without a source configuration.
- The seed exposes an active-custody `verify()` callback. The admitted tooling
  interpreter can borrow its owner's original origin through the existing
  private native pipe without reacquiring the source's exclusive lease. It
  rereads actual policy/source identity and refuses use after its borrow
  closes. Neither the origin facts nor this helper establish independent
  source or publication authority.
- A 12-case source-lock/current-input packet passed in 90.91 seconds. The
  shared source/seed packet passed eight cases in 275.23 seconds, including
  acquisition/consumption certificate changes, public-feed refusal and retained
  compiler selections. Three seed callback/cold-reuse cases passed in 130.85
  seconds. The copied `-I -S` bootstrap/admitted-child proof passed in 50.05
  seconds, including no-reacquisition, live seed revocation and closed-borrow
  refusal. All used the existing 300-second enclosing limit and normal owned
  cleanup. Earlier failing controls are not passing evidence.
- The ordinary caller, actual artifact/profile association, final target
  validation, native publication composition and the existing broader Plan
  and Validation Plan remain open. No ordinary lane or installed runtime was
  enabled, and no completion checkbox is changed by these helper proofs.

### 2026-11-03 - Retained origin and cold admission-tool bootstrap

- Separated the publisher's content-only Git-tree calculation into the shared
  stdlib history reader. Discovery now derives the frozen Dev channel from
  an independently acquired Main commit and validates its recorded
  parent/release/tag association before the existing attested channel reader.
  It does not import fetched tooling or substitute lookup errors for absence.
- Added acquisition-only origin intent before profile selection. Actual
  configured/registered providers retain their existing ownership and source
  preparation; the held origin can later associate with a genuinely selected
  source plan without reacquisition. Source fallback remains a separate gate.
- Composed that stdlib origin with the existing native compiler settings,
  restricted Packaging seed, governed acquisition and immutable tooling
  constructor. Fresh copied-toolkit processes reject ambient semantic imports,
  execute semantic validation under the admitted interpreter, and refuse a
  current seed-wheel revocation after tooling health. Tooling is not activated.
- Local complete packets passed: 45 source-authentication/profile-policy cases,
  35 registered-provider cases, and 21 copied-toolkit/source-identity cases.
  Each retained its original five-minute containment bound and reported normal
  cleanup. Initial new-fixture teardown and native long-path launch failures
  were corrected, not credited as passing evidence.
- The Worktrees connection and enablement checkboxes remain open. Construction
  callbacks remain in the invoking process, whereas native settlement runs in
  the candidate interpreter. A frozen policy signature alone cannot carry live
  source/feed/revocation verification across that boundary. The original
  candidate-owned health/publication/rollback contract must be preserved while
  closing this gap; these helpers do not establish its completion.

### 2026-11-03 - Source-channel prerequisite merged; real Worktrees connection next

#10244 merged as `472a863d3b94369e0c9481ad5415c134f747e7fe` from
`47e2e4837d622327d9728ca67e00c3e5d79c65af`, with current-head Copilot approval,
no review issues or unresolved threads, and required green CI. The merged
candidate's 3,879-unit packet passed in 115.877 seconds under the unchanged
300-second bound and retained fresh coverage evidence. All 28 selected
Linux/Windows native jobs passed; the actual copied-toolkit cohorts passed
10 cases on Linux and 9 on Windows with the declared POSIX-only skip.

The queued-source request fixture uses the existing retained request contract.
The source/profile, constructor, refusal, Manager and disjoint toolkit rows
retain their case selections and six-minute limits. Earlier native failures,
the interrupted profile job and local Windows whole-packet timeouts remain
non-passing evidence, not retrospective qualification or broader budget
exceptions.

No ordinary-consumer Plan or Validation Plan item is closed by this
prerequisite. The next approved #9009 item remains the real Worktrees
installation lifecycle, with its distinct `agent-worktrees` owner/root,
actual release/source-provider selection and current policy/acquisition/
revocation custody through existing health, publication and rollback.
Keep the supported source path and default-false enablement unchanged until
that complete consumer is qualified. #4876 remains open and this effort
remains Active; this merge grants no rollout or finalization authority.

### 2026-11-03 - Read-only source-channel discovery prerequisite

Extracted the existing frozen-source release reader into
`tools/artifact_release_discovery.py` and included that standard-library
owner in the opt-in admission toolkit. Promotion reuse, tag lookup, release
readiness and supplementary-evidence grammar retain compatibility adapters.
Discovery preserves the frozen Dev tag, exact composition, independently
acquired Main ancestry, original subject attestation and complete immutable
asset set. Only an actual channel 404 denotes absence; discovery downloads
the bounded index, not executable bundles.

The copied-toolkit subprocess witness rejects publication imports and
exercises success, genuine absence, permission, digest and ancestry refusals.
Focused contained validation passed 90 reuse/readiness/evidence cases, all
three full toolkit witnesses, 35 metadata/tag/attestation cases, all 12
Git-backed alias cases in complementary bounded cohorts, and the final
69-case packager/release-helper/discovery packet with one declared
POSIX-only skip. Each passing invocation retained the original 300-second
limit and completed normal cleanup with a clean host-state audit. Earlier
aggregate timeouts and host-state-audit failures remain non-passing evidence;
the later cohorts do not relabel them.

Native Windows whole-packet qualification remains incomplete.
Two uninstrumented native Windows attempts exhausted the unchanged
300-second budget at approximately 79% and 91%; a separate per-file timing
diagnostic also exhausted that budget. All three completed normal Job and
temporary-environment cleanup. The trace showed cumulative execution cost
across the existing suite rather than a discovery-reader stall. These are
non-passing results, not permission to increase the budget, omit nodes or
claim native Windows whole-packet qualification. Required CI run
[41628266101](https://github.com/ThomasMichon/copilot-extensions/actions/runs/41628266101)
qualified the reconciled 3,857-node packet in 99.047 seconds and retained
fresh evidence. This does not relabel the native Windows attempts; packet
qualification and native consumer evidence remain distinct.

The native acceptance run exposed a stale queued-source test double on both
platforms: its partial request lacked the retained `killswitch_path` and
`cwd` fields now read by the participant boundary. The fixture uses the
existing `update_driver.RequestSpec` instead, preserving the assertion that
a changed source refuses before participant execution. The focused native
Windows case passed with normal containment cleanup. The failed native run
remains failed; the corrected head still owes a new native qualification.

On the corrected head, both Manager jobs passed and required CI freshly
qualified the merged candidate's 3,879-unit inventory in 116.279 seconds.
The native run's remaining Windows profile job reached its six-minute
deadline: its first 52-case packet passed, but the following constructor
cohort was interrupted. The copied-toolkit and payload-generation witnesses
therefore move together into a disjoint `toolkit` matrix row on both
platforms. Source/profile, refusal, normal-constructor and Manager selections
are retained; no test, timeout or required-unit bound is removed or widened.
The workflow-scope regression checks the exact file routing, backend-fixture
selection and unchanged six-minute limits. The interrupted run remains
non-passing evidence; the split head needs fresh native qualification.

This closes no ordinary-consumer checkbox. Worktrees still needs its actual
source/provider selection, admitted tooling, planning and current-policy
custody through health, publication and rollback. Default enablement remains
false; actual feed/profile publication, full consumer qualification and
installed-state proof remain open under #4876 and the #9009 plan.

### 2026-11-03 - Fresh Manager validation closes first-party source imports

Candidate `c7c4ffe9824536e6bf00c0e31272bf1dbcb74039` completed the canonical
3,783-unit packet and all enforced strict projects. Its exact native run
[41566273690](https://github.com/ThomasMichon/copilot-extensions/actions/runs/41566273690)
completed 31 jobs: 29 succeeded and both Manager jobs failed collection of the
added acquisition file after their original 97 controls passed. This run is
not complete qualification and is not retried unchanged.

The acquisition packet now supplies the declared Manager, process, identity,
update-driver and lease source paths without installing the Manager package.
Its compact fixture root retains the real local Git operations while avoiding
Windows path overflow. This is a below-altitude acceptance correction; runtime
behavior, original cases, integrity refusals and deadlines are unchanged.
Seven source/cleanup regressions passed, including an actual site-free child.
All 52 acquisition cases passed in a fresh tooling-only validator in 90.83
seconds with normal cleanup.

A subsequent local complete workflow hit its original 300-second limit.
Diagnostic evidence showed progressing native controls and repeated source
materialization, hashing and installed-health work, not a hung resolver.
That timeout remains a non-pass. The corrected exact-head complete workflow
must pass on both native runners, together with required CI and review, before
the toolkit gate can close. No timeout, test or cleanup gate is waived; the
parent remains Active with ordinary-consumer, production-feed, release,
measured-savings and installed-acceptance obligations still open.

### 2026-11-03 - Native follow-through preserves actual containment and refusal

The first current-candidate native run,
[41558262555](https://github.com/ThomasMichon/copilot-extensions/actions/runs/41558262555),
selected 31 jobs and failed four; its successful statuses are not substituted
for complete qualification. Both wheel lanes exposed a stale deadline witness
that patched a digest no longer used by buffered freezing. Both Manager lanes
exposed acceptance gaps: Windows ran without the actual contained boundary,
and Linux observed the legitimate earlier completion-integrity refusal.

The deadline witness now expires after a real copy, retaining source-preservation
and owned-partial cleanup assertions. The Manager tests retain all three
corrupt-input refusals, forbidden cold admission and unchanged-marker checks,
while accepting the two explicit integrity-owning error types. No production
deadline, admission or integrity guard changed. The hosted Manager step now
uses the existing owned boundary, retaining its original cases and adding the
installed-layout acquisition file on both platforms without a new matrix or
larger job limit.

Five focused deadline/absolute-UV cases passed in 157.95 seconds. All 130
workflow contracts plus the remaining command-UV case passed together in
181.94 seconds, with normal cleanup. This also repairs stale metadata
assertions while preserving both existing immutable-runtime commands and named
role-construction selection. Final published-head native evidence remains open.
The independently owned packet-size repair merged in #10129; integrate it and
qualify the complete bounded candidate before closing the toolkit source gate.
The parent remains Active and no release or installed rollout is claimed.

### 2026-11-03 - Toolkit candidate reconciled with installed resource layouts

The candidate now uses Manager's existing read-only runtime-resource lookup
for retained slot payloads and source-free wheel assets, without importing its
installer. Both fresh-process installed-layout cases reproduced the actual
missing lease-helper import before correction; all 52 source-acquisition
controls then passed. Copied toolkit SDK controls passed four cases, and 69
attestation/profile/publisher controls preserve the pinned identity and existing
bounded initialization-only verifier retry.

The copied-toolkit source/build/offline-construction/health/reuse witness and
admitted-Packaging semantic witness both passed with normal cleanup. The latter
also executes the canonical aggregate-wheel retention APIs and imports the
actual payload-local process helper with only Packaging installed. Changed
transport identity and insufficient byte budget refuse. This preserves #9319's
custody seam and #9631's cold-caller requirement; #9453's producer work stays
with its existing author.

Current canonical packet and final published-head hosted qualification, review
and required CI remain pending; earlier 1,836-unit results are historical, not
proof for this integration. The toolkit gate stays unchecked until those
outcomes pass. Ordinary promotion also retains #10117's claimed coverage-packet
size repair as a release prerequisite; no evidence limit is widened here.
Ordinary installers remain disabled, and the complete parent
Plan/Validation/Coordination, production feed, measured savings, release and
installed-acceptance obligations remain open.

### 2026-10-25 - Canonical toolkit candidate and admitted-interpreter witness

- The existing payload-invocation generator now has an inert, required-context
  `runtimeAdmissionToolkit` option. It delivers first-party code/resources in
  one self-contained internal layout; no ordinary consumer opts in yet.
  Packaging remains the exact governed tooling dependency, not vendored bytes.
- Extracted the repository's Manager lifecycle adapter and the publication-only
  native exporter. Source acquisition now uses the actual payload-owned lease
  library without importing its installer. The pinned hosted attestation
  implementation is shared with publication rather than reimplemented.
- Windows copied-payload controls pass for all toolkit entry imports, trusted
  native templates, source configuration, actual source authentication/native
  admission/building, offline construction, installed health and immutable
  completed-generation reuse. The separate actual Packaging-seed witness
  imports every entry and semantically accepts a complete profile while refusing
  an incomplete closure, with no other installed tooling distributions.
- The broader regression packet exceeded its existing wall limit and is being
  split into focused bounded packets; that timeout is not qualification.
  All 1,836 admitted units pass with coverage inside the unchanged 300-second
  bound. Focused packets pass 105 owner/acquisition contracts, 31 SDK controls,
  47 retained-source controls and five export/materialization/acquisition
  regressions. A complete Manager command-selection witness also passes
  separately; its measured duration explains why the combined local packet
  exceeded its cap. Both hosted native platforms, review and merge remain open.
  Do not close the toolkit or ordinary-consumer gates from these local
  witnesses. The parent remains **Active**.

### 2026-10-25 - Explicit source preparation merged; real installation next

[Merged evidence and next slice](journal/2026/10.25%20source-preparation.md).
The parent remains **Active**; the next work is the real shared-installer
entry and persisted admission/reuse, not another standalone preparation owner.

### 2026-10-24 - Explicit source-fallback transaction design approved

- #8829 merged as `d78a69266823b4fd6efdc1ccc9a3814cac778d1e`.
  Review `5641295377` approved final head `3fe48e065a39ad7c32632afccc45a7889d6d3e7a`
  without findings or threads; required CI `40157069100` passes.
  The existing wheel-input sub-plan now specifies actual source authentication,
  native exact-wheel selection, admitted source-build inputs, complete offline
  construction/health and independent source-mode receipts/reuse.
- Re-read this Plan and Validation Plan after merge. No source-admission or
  consumer checkbox closes from this documentation-only approval. Start the
  actual source-owner/native-selection integration; preserve existing candidate
  and publisher ownership, artifact-independent fallback and the foreground
  payload/runtime boundary. The parent remains **Active**.

### 2026-10-24 - Bounded exact-wheel preparation merged; source admission next

- #8820 merged as `68223a35d34a77773d65a263e2bb8b140fe0c63b`.
  Final head `8a83d9fabce6ab5e05232ceced670117c0f0077e` passes required CI
  `40155921723` and all six selected Linux/Windows jobs in native acceptance
  `40155955097`. Review `5641244436` is a clean owner-authored Comment with
  no retained concrete findings; both inline policy-reader threads are
  resolved. The documented Maintainer CODEOWNER exception was used; required
  CI was not bypassed and no human approval or rollout is claimed.
- The current 1594-unit packet passes without observed effects in 231.906
  seconds. Native qualification covers the POSIX invalid-origin/IPv6 repairs;
  real reacquisition/reuse verifies that diagnostic counters do not become
  stable identity. This closes only the bounded preparation component and
  its qualification item, not the larger admission/consumer slice.
- Re-read the parent Plan and Validation Plan after merge. The effort remains
  **Active**. Continue with independently authenticated source-mode admission
  and exact fallback-lock acquisition/receipt composition, then real
  consumer/revocation/provider and measured-default gates. Existing publisher
  and candidate-input owners retain their scopes. No production consumer is
  enabled and no rollout authority is inferred from this merge.

### 2026-10-24 - Bounded exact-wheel acquisition implementation

- Implemented the #8728 design under the canonical installer input/process
  owners. Exact selected files are acquired through bounded TLS simple-index
  metadata and pre-request download/redirect trust checks. One owned worker
  bounds DNS, headers and body time; helper/control bytes count against storage.
  The existing snapshot and constructor remain the only byte-custody and
  assembly paths. No dependency resolver, service or proxy was introduced.
- The repository adapter rechecks the actual installation owner, selected
  interpreter and retained native UV settings without compiling or installing.
  Native URL/named/netrc/stored credential inputs remain private. Effective
  policy identity excludes transient retained paths and advancing current-date
  cutoffs, while binding actual feed/trust and semantic seasoning policy.
  Optional exact download origins are validated consistently by Python,
  PowerShell and POSIX readers in the existing owner-bound policy.
- Acquired file/policy facts bind into the existing owned construction receipt
  without altering the approved profile lock. Changed or removed facts cannot
  reuse a numbered generation. Legacy receipt shape is unchanged when the
  optional evidence is absent. Closed-wheel children and retries share the
  acquisition deadline; ordinary source execution defaults remain unchanged.
- Controlled tests exercise real TLS, named authentication, exact byte/storage
  thresholds, blocked DNS and trickling responses, worker settlement and
  complete-profile inspection into a real offline runtime/installed health.
  The real constructor timeout control preserves the selected healthy prior,
  releases its lease and removes partial inputs. Native Windows PowerShell
  passes all 19 download-origin parity cases; final regression/publication and
  Linux hosted evidence remain open.
- The combined development run passed 458 controls and one expected POSIX-only
  skip, but a deadline fault test incorrectly required its target to start even
  when cold preparation exhausted the budget. The repair separates that
  preparation/refusal outcome from a prepared real-child timeout and a delayed
  real Windows guardian startup. The absolute deadline now crosses the existing
  process owner/guardian without renewal and bounds bootstrap-source copying.
  All 102 affected acquisition/configuration/construction/guardian controls pass
  in 401.69 seconds, with one expected POSIX guardian skip on Windows. Existing
  relative-timeout outcomes remain covered. The unchanged required packet
  passes all 1509 units without observed effects in 222.406 seconds at
  `81c7d8c232`; only the two changed admitted-source hashes were refreshed,
  with no node or budget growth. Canonical synchronization, module-size,
  changefile and effort-structure guards pass. Published-head review and
  native qualification gates remain open.
- Publication reconciliation preserved the newer upstream 1594-unit roster.
  Its Windows/Python 3.11 run exposed a missing-platform-attribute mock in the
  newly admitted host-policy packet. All six parser models now explicitly
  create their mocked `os.set_blocking` attribute, as their other POSIX-only
  mocks already do. All 42 host-policy wrapper cases pass on Windows without
  skipping assertions or changing production behavior. The admitted test hash
  is refreshed; the complete current packet passes all 1594 units without
  observed effects in 231.906 seconds at `24b491492a`.
- This is still preparation, not consumer enabling or live feed approval.
  The initial adapter supports system trust on Windows/Linux plus captured CA
  certificates. Unsupported proxy/bypass, keyring, bundled-root/Darwin providers,
  resolver-altering constraints and per-package index routing defer explicitly
  before HTTP rather than being ignored. Integrity/trust refusals remain fatal.
  The parent retains broader provider/source-mode admission, supplied
  revocation/offline reuse, real release/client/helper integration, measured
  defaults, publication and rollout gates; it remains **Active**.

### 2026-10-24 - Acquisition published-head native and review repairs

- #8820's initial head passes required CI and both Linux/Windows wheel-input
  and retained dependency-compile jobs. Windows runtime-policy acceptance
  passes, but Linux rejects 15 invalid-origin cases with malformed JSON:
  the helper's command-substitution failure did not propagate through the
  enclosing captured snapshot. The caller now explicitly fails that snapshot
  so the existing owner returns a structured invalid-policy result.
- Review also identified malformed IPv6 boundary groups accepted by POSIX but
  rejected by Python. The shared native validator now rejects stray leading
  and trailing colons while retaining valid `::`, `::1` and `1::` forms.
  Native parity tests include both malformed examples and valid compressed
  boundaries. Both fixes are synchronized through every native adopter.
  Final-head review and Linux/Windows qualification remain open.
- The repaired policy head passes all six selected Linux/Windows jobs and
  required CI. A fresh review found a separate stable-identity defect:
  per-attempt acquisition counters entered the construction and health hash.
  The generation receipt now projects only validated schema, policy and exact
  file facts; complete counters remain available through acquisition evidence.
  A real TLS reacquisition after unrelated index growth reuses the same healthy
  numbered generation, while changed/removed policy still refuses reuse.
  This regression plus existing snapshot controls passes all 34 cases locally.
  All eight snapshot adopters are synchronized; final-head review/native
  qualification remain open.

### 2026-10-24 - Concrete exact-wheel acquisition design approved

- #8728 merged as `a8f3464ae4121d97360d2c5a9b8c68160a223c7f`.
  Review `5640430980` approved head
  `37339d37955e6eb9752daf00564a03b178caaf8f` with no findings or threads;
  required CI `40140352693` and source-attribution/workflow guards pass.
  The existing Maintainer CODEOWNER exception applies; no CI bypass was used.
- Re-read the parent Plan and Validation Plan after merge. The reviewed
  execution design does not close acquisition, source-mode admission,
  real-profile publication, helper-consumer or rollout gates; the parent remains
  **Active**. Next implement the exact selected-wheel acquisition boundary
  described in `wheel-input-admission.md`, including actual installation-owned
  policy/configuration rather than a self-declared trusted input map.

### 2026-10-24 - Source candidate binding merged; acquisition next

- #8705 merged as `06ae28c96f9f8cf7961b4328cbe07ee2e44ab962`.
  Copilot review `5640331781` approved the repaired head
  `203ef28e19f9a71f08acad0a179f9220b0eaba24` with no open issues;
  all four original review threads are resolved. Required CI `40139089677`
  and native qualification `40139139807` pass, including both selected
  Linux/Windows retained compiler jobs. The managed merge used the existing
  Maintainer CODEOWNER exception, not a CI override.
- Re-read this Plan and Validation Plan after merge and marked only selected
  source/lock input binding complete. The parent remains **Active**; #4876 and
  the accepted helper-consumer gates remain open. No runtime or service
  activation, installed-source receipt or rollout is enabled.
- Next realize bounded governed acquisition from the existing policy/feed
  configuration into the existing inspected/retained wheel boundary, preserving
  named-index credentials, OS trust, explicit download/redirect trust, file
  admission/seasoning/yank evidence, finite budgets and a shared deadline.
  The build-tool trust helper's default-index allowlist is not by itself a
  runtime download-chain authority; no second resolver or personal policy file
  is introduced.

### 2026-10-24 - Source candidate review repairs

- Addressed #8705's four findings: updated the exact optional-lane workflow
  assertion; refused effective universal/platform overrides in native candidate
  mode; required complete canonical retained-source coverage and matching
  original digests before compilation; and propagated the caller's deadline
  through retention entry, both settings probes and per-chunk source copying.
  A transient copy-time edit cannot be hidden by restoring the original before
  candidate consumption.
- Reused the existing configuration companion to keep canonical modules below
  their cap, preserving ordinary preparation defaults. Synchronized the two
  canonical helpers across every existing adopter and added the affected
  plugin/standalone changefile. Refreshed only their two source hashes in the
  required unit manifest; its node selection and budget are unchanged.
- The development regression packet passes **562 tests**, with one expected
  POSIX-only helper skip on Windows. Contract, synchronization, documentation,
  feed-neutrality and Python lint checks pass. The unchanged required packet
  passes all **1509 units** without observed effects in **198.360 seconds**
  against the repaired source bytes before publication. Committed-diff module,
  changefile and effort-structure guards pass. Repaired published-head CI/native
  review gates remain open. This is still an
  input-binding component, not governed acquisition or an enabled constructor;
  the parent remains **Active**.

### 2026-10-24 - Explicit helper-consumer custody acceptance

- Accepted the remaining immutable-helper consumer slice described in
  #4876 comment `6390022767` from the continuing #6234 owner. The complete
  closure/extras, standalone, second-consumer reference survival, matched
  hardlink-aware allocation, cell/trust, two-installer/two-marketplace and
  recovery/rollback gates are retained above as unchecked work in this existing
  admission/consumer/retention objective.
- Acceptance transfers only that bounded helper slice; it does not make it
  implemented, close either parent or transfer publication ownership. The peer
  retains the lean-runtime parent and native engine/application follow-through.
  No source-lock/acquisition duplication, broker/shared venv, production
  activation, new feed or model/corpus change is authorized.

### 2026-10-24 - Selected source/lock candidate binding

- Added repository-only `retain_source_lock` composition of the actual
  installation-owned planner, existing `SourceIdentity` receipt/assembly
  validator and #8600's retained compiler. The existing authority supplies
  the independent source selection; a self-consistent receipt alone is not
  origin approval. The adapter never discovers another release or needs an
  artifact manifest.
- The selected source is compared before and after retained resolution. A
  native isolated probe reuses the existing toolchain marker-query script to
  verify the exact selected interpreter's environment. The candidate freezes
  source identity, policy, target/capability, declared extras, source trigger,
  exact applicable pins/hashes and requirements digest while retaining payload
  custody through consumption. Unknown extras cannot silently become base.
- Positive controls exercise real source receipt validation and UV with fresh
  offline inputs and a nonempty dated loopback feed. The focused packet passes
  194 controls across source binding, real policy composition, compiler and
  optional-lane contracts. Inclusive byte limits, independent-selection/source/
  target refusal, child failure, timeout and cancellation cleanup are covered.
  The feed fixture required HEAD as well as GET; its correction changed no
  production resolution policy.
- This realizes the reviewed source-fallback input-binding seam, not a complete
  inspected-wheel profile, governed acquisition, reusable admission receipt or
  deployed constructor. Private installation policy stays in the local
  candidate, not public release records. No runtime entrypoint is enabled.
  The existing optional Linux/Windows compiler lane includes the new controls;
  no effectful matrix or new node joins required unit-only CI. Publication,
  native qualification and review remain open; the parent stays **Active**.

### 2026-10-24 - Retained source compiler merged; identity/lock binding next

- #8600 merged as `83e229b971603bacf09e82bf3abfd859993624cc` after
  review `5640072155` approved final head
  `df26db14fa9f8da90639c846d787ba0a7e121bdd` with no open issues.
  Both fixed review threads are resolved. Required CI `40133369446` and
  native compiler acceptance `40133469410` pass; both selected Linux and
  Windows jobs are green. The managed merge used the existing Maintainer
  CODEOWNER exception, not a CI override.
- Re-read this Plan and Validation Plan after merge. Marked only the bounded
  export component complete; the parent remains **Active** and #4876 is open.
  Pulled the owned worktree onto the actual squash merge without retaining
  duplicated upstreamed changes. No production consumer or rollout is enabled.
- Next bind independently selected source identity, fallback trigger, target/
  capability and exact candidate output through the retained transaction.
  The existing source receipt validator establishes byte consistency, not
  origin approval. Retained metadata remaps paths, so compare the selected
  original source through existing snapshot custody rather than treating a
  transformed assembly hash as a second source authority. Exact wheel-profile
  closure and governed acquisition remain separate gates. Preserve #6941's
  contributor-owned candidate-input generation.

### 2026-10-24 - Independent retained source-graph export

- Added an explicit `retain_uv_source_compile` API to the existing retained
  transaction. Native UV resolves the retained local graph's transitive
  requirements while omitting only unconditional local mappings required by
  each owning project's unmarked base dependencies. Root metadata does not
  suppress its own registry identity. Ordinary compile still refuses directory
  dependencies. Effective omission drift, disabled local sources, ambiguous
  identities, direct local requirements, conditional/alternative or optional-only
  local mappings, remote inputs and local artifacts refuse; ordinary third-party
  named-index mappings remain supported.
- This realizes the reviewed source-fallback contract's candidate-export seam,
  not its origin approval, exact installation receipt, governed acquisition or
  consumer enablement. The caller must bind independently selected source
  identity, lock and trigger before the existing constructor can use them.
  No artifact manifest is required and no second constructor is introduced.
- Canonical helpers are synchronized across their existing adopters with a
  changefile for every affected plugin. The tests extend the existing optional
  native compiler lane; no effectful test joins required unit-only CI.
  Candidate-constraint generation remains owned by the external #6941.
- Before review repair, targeted validation passed 331 controls, including real dated-feed
  source retention, transitive seasoning/hash export, missing-age refusal,
  ordinary directory refusal, named-index preservation and cleanup.
  Install-contract, helper synchronization, Python lint and diff checks pass.
  The unchanged required packet passes all 1497 units with no observed effects
  in 234.219 seconds at `aee33e0ffb04d74f2d671acdef586e5d781cd65e`.
  Published-head Linux/Windows qualification passes on the initial code.
  Review found inactive marker/extra references could hide registry pins.
  The repair adds explicit ambiguity refusal, root-metadata registry identity
  and recursive-local controls (71 compiler checks pass). Recursive requirements
  parsing and compile composition move to the existing configuration companion
  without changing callbacks, keeping every policy copy under the 1000-line cap.
  The repaired development regression packet passes 411 controls with one
  POSIX-only installer-helper skip on Windows. Install/sync/changefile/module,
  documentation, feed-neutrality, lint and diff guards pass. The unchanged
  required packet passes all 1497 units without observed effects in 216.672
  seconds at `cfffe6ca4eb359e5f3921fd199f9f1e08a5ef6d8`. Repaired published-head
  CI and both Linux/Windows compile lanes passed. The next review found
  configuration-only project mappings could still omit an actual registry pin.
  The follow-up rejects explicit project contexts and ambient projects outside
  compiled inputs, with nine argument/environment/ambient regressions across
  direct, recursive and metadata inputs (80 compiler controls pass).
  Rebased onto current development while preserving its newly admitted unit
  entries. The current development packet passes 421 controls with the one
  expected POSIX-only helper skip on Windows. The current required packet
  passes all 1509 units without observed effects in 208.547 seconds at
  `5ec1b831ee7bcc1f449e30017974aec2bb191f4f`. Final published-head CI,
  native qualification and review remain open.
  The parent Plan and Validation Plan remain open.

### 2026-10-24 - Policy/release planner merged; exact source lock next

- #8586 merged as `9e29b923da2ebc0b2c6c28b2b9ac419d24a0ef81` after
  Copilot review `5638219232` approved exact head
  `cedc19c9ecac5a81579e8dc5a82b81afd6885f45` with no open findings.
  The one fixed review thread is resolved. Required CI `40093452938` and
  native acceptance `40093501724` pass; all four selected Linux/Windows
  wheel and runtime-policy jobs are green. Merge used the configured
  Maintainer CODEOWNER exception, not a CI override.
- Re-read this Plan and Validation Plan after merge. Marked only the bounded
  planning component complete; the parent remains **Active**. No installer,
  source acquisition, real profile producer or production runtime is enabled.
- Continue the independent source-lock seam using the retained compiler and
  existing selected-source identity. The compiler freezes effective resolver
  configuration and exports hashes; neither result alone authenticates source
  approval or feed admission. Reuse the existing source/retention owners.
  Candidate-constraint generation is already owned by the still-open external
  contributor PR #6941; do not duplicate or supersede that contribution.

### 2026-10-24 - Installation-policy and release-selection composition

- Added the repository-only `plan_installation_profile` adapter using #8494's
  real owner-bound resolver and #8568's retained release authentication, not
  another configuration reader or caller approval map. The result freezes the
  resolved policy and either retains authenticated release selection or requests
  permitted source fallback with an explicit availability trigger.
- Typed `ProfileUnavailable` separates absent approved records from malformed,
  ambiguous or unapproved records. Invalid lock preferences remain validation
  failures. A supplied release subject authenticates even if its artifact was
  not discovered; integrity, I/O, provenance and cancellation do not fall back.
  Existing managed/profile-aware publication holds remain unchanged.
- Local validation: 147 policy/release/exact-selection/installation-policy
  controls pass, including an isolated fresh Python caller with no artifact
  infrastructure; touched Python lint, diff checks and the install-contract
  guard pass. The optional Linux/Windows wheel lane includes the new tests.
  Required no-actor inventory changes only the already-admitted selector hash;
  effectful planner tests do not join that packet. Full packet, native remote
  qualification and review are pending publication.
- Review on #8586 found preference validation was skipped when the index was
  absent. Moved the shared validation ahead of every availability branch and
  covered malformed/duplicate preferences with present, missing-index and
  missing-artifact inputs. Required CI and all four optional native jobs passed
  the original head; the repaired head must qualify separately.
- This is not source verification, an exact source lock, acquisition admission
  or production enablement. The parent stays **Active**; complete the independent
  source-lock/feed-admission seam and real profile publication next.

### 2026-10-24 - Release approval adapter merged; policy/source composition next

- #8568 merged as `f0722fcab7127f2709f239a3931db7cf8df0f40d` after
  final-head approval with no findings or review threads, required CI success
  and all five selected native jobs: Linux/Windows wheel inspection and policy
  readers plus macOS guardian follow-through. The canonical effort was re-read
  after merge; no parent acquisition or runtime gate is inferred complete.
- The eligible no-actor inventory admits the updated promotion-validator hash
  without adding a node or effect: its complete packet passed **1,497** tests.
  Required CI also exposed three stale first-use guardian copies after #7753
  reached the merge base. The normal generator synchronized those copies,
  all four affected consumers received changefiles, and the existing guardian
  settlement controls passed. No failing check was bypassed.
- #8494 supplies the actual owner-bound `resolve_runtime_profile_policy` API:
  no-file CPU-first/artifact-preferred/source-permitted intent, explicit
  capability retention/migration and stricter optional policy. Its `policyId`
  is an invalidation input, not profile approval or publication permission.
  The next owned stretch composes that existing resolver with authenticated
  release selection and independently locked governed source mode. It must
  not introduce another policy reader or relax a blocked artifact lock.
- Real profile production/publication, approved acquisition/redirect/withdrawal
  evidence, production budget measurements, unchanged admitted offline reuse,
  source fallback and native engine application remain open. No production
  consumer or local rollout is enabled; #4876 stays **Active**.

### 2026-10-24 - Existing release-channel approval adapter implementation

- Traced the owning first-use/update/native construction path. Installation
  provenance, installation-mode selection and deployment publication permission
  do not approve a dependency profile and were not repurposed as approval.
- Extended the existing signed promotion index and pinned hosted Main
  attestation verifier with a versioned exact-profile extension. Pre-signing
  validation binds it to the actual first-party manifest, primary wheel and
  selected vendored wheels. The release selector retains bounded private
  subject bytes, verifies them before deriving whole-record approvals and
  requires independently selected release/manifest/target/capability facts.
  It introduces neither a personal approval map nor a new trust directory.
- Native regression controls cover replacement during authentication, private
  input custody, forged origins, mismatched selection, byte limits and cleanup
  after signature failure, timeout or cancellation. The compatibility sweep
  exposed a workflow fixture discarding its real composed candidate report;
  all four affected checkout-attribute cases now pass with that report supplied
  to the existing frozen-candidate exporter.
- Reconciled with #8494's merged `resolve_runtime_profile_policy` adapter:
  it supplies the existing owner-bound CPU-first policy intent, not approval.
  The release adapter is complementary; no second configuration reader is added.
- This is only the release-channel adapter. Real profile production and
  publication, composition with that adopting-policy baseline, admitted governed acquisition,
  source-mode selection with its independent exact lock, measured production
  budgets and runtime consumer integration remain open. No installer is enabled,
  no deployed capability is claimed and this effort remains **Active**.

### 2026-10-24 - Closed offline constructor component merged; authority integration next

- #8534 merged as `bd4c5539a3336b02c828e26e3d1a3e8ccf1cef5d`.
  It composes inspected profiles and exact snapshots with the existing
  `_candidate`/`_construct`, private policy transaction and installed origin/
  health/retention owners. Source receipts remain schema 1; explicit closed
  receipts bind the whole profile/lock and actual versions, closure and
  hash-qualified archive origins. No new allocator or approval source exists.
- Native Windows read custody now denies writers and deletion while permitting
  independent readers and extended-length paths. It fixes the reproduced
  CPython 3.14/NTFS last-access change-time false refusal without relaxing
  path/byte integrity; POSIX change-time checks remain unchanged.
- Review found and tests reproduced oversized health argv (70,534 characters
  for a valid 97-wheel closure) and caller-relative UV paths in a private cwd.
  Health now verifies parent digest bindings against the existing owned
  receipt, keeping complete records out of argv; canonical UV selection binds
  an absolute executable before retention. All derived consumers are synced.
  The oversized policy module and stale exact-source admission were corrected,
  not bypassed. The no-actor inventory, module cap and CI bounds are unchanged.
- Final head `2aa7c0a230962e72f2316c20568fd46200d4203a` has approval
  `5637805887`, no overview findings or unresolved threads, green required CI
  `40082957848` and all six Windows/Linux native jobs in `40083043781`.
  Local validation includes the 133-case native cohort, subsequent 100-case
  large-closure/profile cohort, focused source/path controls and the 68-case
  canonical candidate suite; concrete scope and tooling correction are in
  [the component journal](wheel-input-admission.md).
- The effort remains Active. The next owned stretch establishes the actual
  existing release/configuration approval adapters and approved baseline,
  followed by bounded approved-source acquisition and authority-selected exact
  source fallback. The generic adapter remains this effort's prerequisite;
  #6737 retains native CPU/accelerator engine application, not a transfer of
  this parent gate. No production consumer, fallback or rollout is claimed.

### 2026-10-24 - Exact-set snapshot component merged; constructor remains open

- #8523 merged as `1c386200bd4297e0bb5321d43185e485f75777bd`.
  The shared helper retains ordinary unlinked inputs as read-only exact copies
  and streams under the existing private temporary-input owner. It shares one
  deadline and explicit count, per-archive, closure-byte and temporary-storage
  limits; snapshot verification composes with the complete-profile verifier.
- Thirty native snapshot controls cover inclusive limits, replacement, mutation
  across the set, growth/read/write failures, final-EOF deadline, cancellation,
  caller-input preservation and actual isolated `-I -S` bootstrap. The combined
  local snapshot/archive/profile/bootstrap/source-binding cohort passed 289
  cases, with one POSIX-only installer case skipped on Windows.
- Final-head review approved with no findings or threads, required CI passed,
  and all four Linux/Windows inspection and real-built/offline artifact jobs
  passed. The first CI refusal for incomplete shared-consumer release metadata
  was corrected with changefiles and a fresh green run, not bypassed.
- The next stretch integrates an explicit closed wheel mode through the existing
  canonical transaction, constructor, installed-origin receipt and health/
  completion owner. Ordinary source-policy checks remain intact; no arbitrary
  record/hash or callback becomes profile/feed approval. Authenticated adapters,
  acquisition, actual offline construction/reuse, source fallback, retention and
  rollout remain open. This effort stays Active and the worktree is retained.

### 2026-10-24 - Bounded inspection component merged; retained assembly next

- #8419 merged as `90663eab5b44d2d63032fa8a0ac95cf016ce8d6d`.
  Its shared stdlib archive verifier is synchronized across all five Python
  consumers. The existing complete-profile API retains exact complete sets,
  actual metadata, closure budgets, strong runtime RECORD hashes and strict
  first-party promotion policy; no production profile consumer was enabled.
- On the reviewed final head, required CI passed all 1,414 selected cases and
  all four Linux/Windows inspection and real-built/offline artifact jobs passed.
  The admitted coverage report is 16,547,830 bytes under the unchanged
  16,777,216-byte cap. Redundant test labels were reduced with all prior cases,
  bodies and assertions retained; the final-EOF regression adds one case.
- The next owned stretch retains the exact selected inputs under explicit
  count/total-byte/storage/deadline budgets, then composes closed offline UV
  assembly and mode/profile/policy/source/artifact receipts through the existing
  constructor and retention owner. Ordinary source-policy refusal of
  `--no-deps` must not be bypassed to obtain an offline transaction.
  Authenticated approval/acquisition, reuse/revocation, source fallback,
  native/fresh construction, retention and authorized rollout remain open.
  The effort stays Active; neither this component nor its merge is completion.

### 2026-10-24 - Shared-installer wheel-input continuation

- Resumed the retained consumer scope after the publication milestone.
  The shared constructor now supplies frozen source inputs, retained UV
  execution, candidate health and construction/retention custody; it does not
  yet realize the selected runtime profile from inspected wheel bytes.
- The [bounded consumer sub-plan](wheel-input-admission.md) precedes its
  implementation. It preserves existing authority/profile and candidate-input
  owners and keeps byte consistency distinct from permission, source fallback
  and service activation. No new runtime loader, global cache or rollout is
  enabled by this proposal. The parent effort remains Active.

### 2026-10-15 - Historical implementation, freshness and publication receipts

- #6697 merged at 01:26:21 UTC as
  `5f871e58301e79f395f76be67f030675efb1e22b`. Published head
  `8f615bc2b426d308f817050830868e683a903462` received review `5526821509`
  with zero findings; [CI run 38663542017](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38663542017)
  passed all 29 actual checks, including Index job `116191357279`.
- The authorized rollout changed only
  `strict_required_status_checks_policy` to `true` on existing main ruleset
  `18553911`. Writable-field readback preserved its other rules, conditions
  and Admin-role `always` repair bypass. This records the configuration
  observed then, not a new policy operation or current ruleset attestation.
- [Old-flow run 38664339697](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38664339697)
  passed build, attestation, promotion and publication using trusted
  workflow/signer source `f327cf44793c60321bc205eddadccaeda3d5ee43` and
  validated dev `4f7b62facbe44df61f159dcde9b1afb11d34b3ea`. #6789 merged
  to main `c33ccea3da5effc6f21b9e8c2ee726f8e4a85902`; the release-health
  observer recorded thirteen non-draft first-party releases with nonempty
  assets targeting that merge. This was old-flow publication, not evidence
  of #6697 inclusion or its pre-merge availability gate.
- [Containing run 38668602887](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38668602887)
  checked out the #6697 merge under trusted main `c33ccea3...`, but Vault
  job `116206228023` failed
  `test_posix_pid_fallback_waits_for_live_owner_and_reaps_dead_one`: the
  waited dead-child probe returned `refused`, not `acquired` (one failure,
  288 passes, ten skips). Artifact build, attestation and publication were
  skipped; the no-op promoter was not release proof. This dated failure
  predates the final merged #6551 repair.
- These historical receipts preserve the implementation/publication
  distinction. They do not establish any subsequent promotion, installed
  rollout or consumer acceptance, and do not complete the broader effort.

### 2026-10-14 - Non-admin merge authority and explicit post-merge verification

- The operator selected an isolated Actions-token squash merge, rather than
  a new application credential or removal of the administrator repair escape.
  The owner PAT still creates the exact candidate branch/PR and publishes
  artifacts; it must never authorize the routine merge. That merge runs in a
  fresh job with no checkout, setup action, downloaded artifact or repository
  code. Server-enforced strict base freshness complements the atomic expected
  head. Its rollout changes the existing main rule in place and preserves its
  administrator escape, rather than creating a blanket no-bypass ruleset.
- A main control repair may advance main beyond the latest published release.
  Publication verifies an exact release snapshot on main; it must not require
  that snapshot to remain the branch tip. Human repairs remain shape-validated
  workflow/control changes, not an exception admitting arbitrary source.
- An Actions-token merge suppresses automatic push workflows. Completion
  therefore owes explicit dispatch and successful immutable-snapshot evidence
  for both existing main-push consumers: CI and Workflow lockdown guard.
  Read-only CI uses the state-derived promotion tag; the check-publishing
  guard runs only from trusted main and verifies target ancestry before
  executing the exact merged implementation. Dispatches pin the expected merged SHA,
  and must fail on a moved tag, wrong run identity, skipped required refresh,
  failed job or deadline. This is a new event contract coordinated with #6237,
  not retrospective proof that its earlier automatic-push lane ran.
- This closes the exact-candidate ordering/identity intent in the existing
  promotion pattern. Consumer artifact use and governed verified-source
  fallback remain optional and independent of publication proof. No live
  policy change or completion claim is made by this design entry.
- Implementation isolates both write-capable orchestration jobs from all
  third-party checkout/setup actions. The dispatch verifier is fetched from
  the immutable trusted workflow commit, not the candidate or a mutable
  branch. Promotion dispatch preserves the complete main-push CI coverage
  and existing bounded tiers rather than selecting the unrelated manual
  exhaustive suites. Its aggregate requires every main-push job to succeed.
- Broad publication/source validation exposed and fixed five new
  contract/fixture failures; the related promotion batch then passed 257 cases and
  exposed only a native test launcher choosing the WindowsApps WSL shim.
  Switching that fixture to the existing native Git Bash selection passed
  all ten actual shell-guard cases. Final merge/dispatch/watchdog contracts
  passed 118 cases, including strict-policy absence, stale base, moved head
  and tag, exact workflow SHA, pagination, skipped coverage and idempotent
  dispatch. The final coherent merge/tag/dispatch/watchdog/fleet selection
  passed 159 cases in 92.56 seconds. Python lint, whitespace and full
  module-size guards passed.
  Hosted exact-head review/checks, containing release, new trusted-flow
  publication proof, strict-rule activation and authorized rollout remain
  open; Windows local evidence is not Linux-hosted evidence.
- Source-owned rebase onto current dev preserves the independently merged
  small/production retention tiers and manual exhaustive budgets. Promotion
  dispatch still selects the current push tiers and 120-second fleet bound,
  not the manual exhaustive lane. The integrated workflow contracts passed
  116 cases; real contained fleet admission/equivalence and both retention
  windows passed three cases without widening their bound.
- Native review found the relocated tag step had lost its former job's Git
  identity and authentication setup. The writer step now configures the bot
  identity and non-persisted GitHub CLI credential helper before the actual
  tagger. A fresh native Git-repository execution of that exact shell step
  creates the annotated remote tag and output receipt with no ambient Git
  identity and no persisted token. That contract and its coupled credential/
  CI-selector checks passed four cases; the Windows changed-path lane now
  selects it as well.
- Native review correctly rejected caller-supplied tag/SHA consistency as
  authority for privileged source-attribution execution. The revised guard
  keeps its definition main-only, independently verifies the exact release
  against the immutable main control snapshot before checkout, and executes
  only that verified release implementation. The coordinator records both
  control and target identities, rather than requiring control HEAD to equal
  the published release. This closes the trusted-admission and compatible
  execution intent in `visions/main-owned-workflow-control/README.md`; it
  does not introduce mutable contribution imports or a new credential.
  The focused trust/metadata/event-policy selection passed 99 cases,
  including executing the literal guard against self-consistent off-main
  targets and tag dispatches, and allowing a newer main control snapshot.
  Live GitHub comparison accepted the immutable main snapshot and refused
  the unmerged PR head with a no-common-ancestor error; no fetched code
  executed. Hosted review/publication proof and strict-rule activation are
  still outstanding.
- Review caught a real post-merge liveness defect: scanning all retained main
  dispatches would exhaust the bounded pagination limit even with the exact
  matching run on the first page. Both workflow lookups now use the owning
  promotion's immutable API `created_at` as an inclusive lower bound, never
  a retry's later start time. A 1,500-row unrelated-history regression proves
  exact-run reuse and duplicate-run refusal; malformed owning-run identities
  or timestamps fail before dispatch. The focused workflow/readiness/retry
  selection passed 119 cases in 75.92 seconds, and touched Python lint and
  whitespace checks passed. A read-only live GitHub query accepted the encoded
  timestamp qualifier and returned no out-of-scope rows. This is API-filter
  evidence, not an actual publication or Linux workflow execution.
  The operational reference now correctly distinguishes the merge job's
  non-admin write-capable Actions token from the owner release PAT.
- The next review had no Medium/High findings. Its useful Low-severity
  documentation correction clarifies that dispatch reuse is scoped to the
  same run-attempt identity. An Actions rerun increments the attempt and
  dispatches new consumers; it still uses the original run creation time
  as the inclusive discovery bound. This does not change the implementation
  or claim reuse of a prior attempt's consumer runs.
- Exact-head hosted CI run `38659619307` exposed a separate measured budget
  failure, not a test failure to bypass: `agent-index` job `116181814124`
  exceeded its eight-minute whole-job limit after every test and cleanup
  step succeeded. The split suites reported 375 passed/23 skipped in 305.64
  seconds and 99 passed in 2.52 seconds; the runner wrapper also reported
  success. Hosted setup and teardown brought the job to 8 minutes 2 seconds,
  and the platform cancellation correctly failed the aggregate gate.
  The index plugin now shares the existing twelve-minute dispatch bound;
  all other plugin job limits and every test/aggregate condition remain
  unchanged. This narrowly fixes the observed setup/test/cleanup allowance,
  rather than retrying an undocumented failure or skipping the required gate.
  A new hosted exact-head run must still prove the correction.

### 2026-10-14 - Candidate-scoped readiness before merge

- Reconciled current #6535/#6632 publisher repair, #6639 boundary-hardening,
  #6237 workflow consolidation and open PR custody before taking the missing
  ordering seam under #4876. The operator now authorizes relevant rollouts
  and requires continuing through an actual clean promotion with every
  artifact-publishing job green. Existing serialized updater and observer
  owners retain their work; no competing updater or release dispatch is
  introduced.
- Implementation retains squash promotion and actual-merge version-tag
  binding. A separate immutable candidate prerelease carries the same
  attested index and complete bundle set before the PR is created or merge
  is enabled. The gate verifies source composition, uploaded metadata and
  every downloaded byte using read-only authority; failure never arms
  merge. Failed candidates cannot poison stable version tags or authorize
  source installation. The final publisher independently rechecks that
  ready set without repairing it, then retains its actual-merge checks.
- Client consumption remains optional and no installer fast path is
  enabled by this slice. Source fallback, lock authority, dependency
  governance, integrity refusals and the open consumer/retention gates
  remain unchanged.
- Initial scoped validation passed 261 artifact/source/publication cases,
  then 34 readiness/merge-wait cases including actual binary subprocess
  transport and a real Git candidate/non-ancestor squash source-binding
  check. The exact-candidate retry addition passed its two native Git
  cases plus the existing protected-main candidate-push contract (three
  cases); touched Python lint and whitespace checks passed. A retry
  preserves the original candidate when only generated time/tag state
  changes and refuses a source change without moving either remote ref.
  Hosted publication and rollout remain open until a normal containing
  promotion proves every publishing job green. Installer clean-room
  validation is not claimed by this pipeline-only slice.
- Implementation PR #6697 is open against `dev`; it is not merged or
  released yet. Final scoped readiness/CLI/merge-wait/attestation and
  trusted-adapter validation passed 46 cases. Native review and required
  CI are pending. The owning session retains actual promotion/publication
  and authorized rollout follow-through rather than treating PR creation
  as completion.
- Its first current-head native review found two real omissions: enabling
  auto-merge did not durably bind a later merge to the verified head, and
  explicit CI selectors omitted the new readiness/retry suites. The fix
  removes auto-merge entirely: the waiter uses read-only authority while
  checking the exact PR head and required contexts, then performs one
  direct squash merge with an atomic expected-head condition. A head or
  policy race, expired deadline or missing write authority fails without
  leaving auto-merge armed. Existing PR lookup is exact and fail-closed.
- Changed-path required CI now includes the full new logic contracts on
  Linux and focused native Git/binary transport contracts on Windows,
  with selector regression coverage rather than an unconditional new
  matrix. The revised readiness/waiter/credential contracts passed 50
  cases; all three changed workflow shell bodies passed native Bash
  syntax validation. Fresh exact-head review and required CI remain open.
- The next native review identified a distinct identity gap: readiness
  selected the remote branch SHA rather than retaining the trusted
  promoter's returned commit. The promoter now appends its actual pushed
  SHA directly to the step output file; readiness rejects a moved or
  deleted ref before any publication and never reselects identity from
  that ref. PR lookup, merge and final publication retain the same
  producer identity. Final binding additionally compares the entire
  candidate and merge trees, including the state/coverage paths excluded
  from wheel identity.
- The resulting 75 scoped cases pass, including executing the actual
  readiness Bash body against moved/deleted refs, direct output-file
  receipt/no-op tests, real Git state-only substitution refusal and the
  existing immutable-publisher contracts. Updated the prescriptive
  promotion pattern and contributor release flow to match direct
  expected-head merging rather than recommending auto-merge.
- A third native review correctly rejected the remaining normalized
  retry adoption itself. The replacement pins the platform's immutable
  run-created UTC time and fixed workflow Git metadata, recomputes the
  entire candidate SHA and accepts only that exact remote SHA. No
  mutable branch contents establish authority. The existing state-derived
  idempotent tagger now names the final tag from the recorded stem,
  preserving the same frozen preparation identity.
- The complete promoter/readiness/retry selection passed 84 cases, with
  one new forged-state fixture checkout corrected and its refusal then
  passing independently. Merge/tag contracts passed; the ten real
  trusted-adapter contracts also passed after their copied trusted-tool
  fixture included the new helper. A counterfeit candidate-side helper
  remains an execution trap rather than a trusted fallback.
- Required Windows CI exposed a separate real 120-second fleet-suite
  limit and enclosing seven-minute cancellation, not supersession. The
  isolated fixture-only repair retains all previously selected tests and
  the 256-row/query/VM assertions, batches read-fixture population in one
  durable transaction, and checks equivalence with actual admission.
  Its owner reports two complete unchanged-budget runs: 598 passed,
  six platform skips and seven existing explicit-tier deselections in
  95.48/98.45 seconds, on local Python 3.14.7, not CI 3.12.10.
  Independent coordinator execution passed all three affected
  equivalence/read/retention contracts. Hosted CI remains the required
  proof of the integrated seven-minute lane; no budget is relaxed.

### 2026-10-14 - Reviewed ordering contract merged; source updater unblocked

- Intent PR #6621 merged at `52067d5e707f9bb48dc0ce496132b390360379db`
  after native Copilot approval of exact head
  `721e71f895a0bd90ad0f7ce3f53d7ba43b74cb8d`, no unresolved threads
  and all required CI contexts succeeding. Promotion-time artifact readiness
  is mandatory before merge; client artifact consumption remains optional.
  This lands reviewed intent, not the pipeline-ordering implementation.
- The sole already-authorized updater reports its normal unified
  source/venv update completed with exit 0 against released source
  `f327cf44793c60321bc205eddadccaeda3d5ee43`, with no first-party
  artifact identity selected and no package-policy override. It separately
  verified installed production file identities and the corrected runtime
  dependency floor. The update retained command-receipt refusal warnings,
  a supervisor-reconciliation warning and a missing optional local tool;
  this is not a universal service-health or clean-room PASS.
- The next implementation slice is the pre-merge readiness/final-binding
  seam with the existing workflow and publisher owners. Reconcile current
  claims and branches before editing; do not duplicate #6535/#6632/#6639
  publisher repairs or #6237 workflow work. Client artifact admission,
  authority-approved locks, fallback isolation, native clean-room proof,
  retention and the remaining validation obligations stay open.

### 2026-10-14 - Promotion must finish artifact production before merge

- The operator explicitly separated mandatory promotion-time artifact
  production from optional client consumption. The prior non-blocking
  source-promotion proposal is superseded before implementation.
- Normal run `38519804724` built and attested artifacts, then merged #6642
  to main `f327cf44793c60321bc205eddadccaeda3d5ee43`. Its post-merge
  publisher `115719534253` failed the same temporary-index removal using
  older trusted tooling at `f5e4e30353a076aec74781e6ef5cfe5df474e939`.
  The ordering allowed source to become current before asset publication.
  #6633 is contained in the new main, but later successful publication
  has not been established here. Existing publisher/workflow custody stays.
- A direct read of the new main's runtime plugins/shared libraries found no
  Python artifact-manifest/admission integration. The reported updater
  owner then confirmed the hold was its coordination prerequisite, not an
  executable artifact rejection: no updater had run against that new main
  and no first-party artifact identity had been selected. The owner removed
  that extra gate and retained one already-authorized update through the
  existing source/venv path; its actual installation result remains pending.
  Publication proof for this campaign is not an agent-only install/update
  prerequisite. This investigation started no second updater, rerun or
  deployed-copy edit.

### 2026-10-14 - Explicit local fallback; artifact publication remains incomplete

- The operator retained exact authority-owned locks, then explicitly required
  a client-side local-venv fallback for artifact/dependency unavailability.
  The proposal now separates the normal artifact lock from an authorized,
  independently recorded source-build lock and revises the Runtime Assembly
  intent before implementation. Neither path may bypass package policy.
- Promotion `38508930963` actually merged source through #6631 to main
  `f5e4e30353a076aec74781e6ef5cfe5df474e939`, then its asset publisher failed
  while filtering a temporary Git index against a different checkout.
  Canonical repair #6633 merged as
  `871dd56f430ee787ff60fa5395992729192fa383`; source-identity hardening
  #6628 is separately owned. No competing repair or manual retry was created.
- The earlier queued `38517616929` was cancelled without jobs. Subsequent
  normal promotions remain owned by the release steward; successful
  post-repair artifact publication and immutable retry are not yet verified.
  Source promotion, artifact publication and installed-runtime rollout are
  separate outcomes, not interchangeable completion claims.
- The plan now requires optional artifact failures to be reported/retried
  independently of validated source-release availability, without weakening
  source, artifact, attestation or immutable-publication checks. This is
  reviewed intent, not a deployed workflow or installer behavior change.

### 2026-10-13 - Native signing reached; publication and consumer admission remain open

- Genuine promotion `38479483177` passed the native/full lanes, first-party
  build and attestation, then failed promotion because the Bridge coverage
  baseline was absent. The already-owned sibling-fixture import repair #6597
  merged normally; no competing repair was published.
- Containing promotion `38484939290` passed all suites, enrolled baselines,
  artifact build and attestation, but its final consumer rejected
  `manifest payload hash differs from candidate`. Run `38487345996`
  repeated that refusal. These are native build/signing evidence, not
  successful release publication or immutable-retry proof.
- Canonical source correction #6604 and its dev workflow mirror #6611 are
  merged. Current issue #6535 separates the already-owned trusted-main
  bootstrap from a bounded source-identity durability follow-through.
  This effort retains broader #4876 custody and does not duplicate either
  repair, dispatch another promotion or authorize an updater.
- #6568's separate Windows landing timeout is now linked to the older
  open PR #5694, which already modifies the exact fixture and owns repeated
  normal-budget acceptance. Its evidence was attached there; the untouched
  investigation workspace finalized normally. The timeout issue remains
  open pending the canonical owner's full-file and complete-portfolio proof.
- The operator delegated consumer-policy selection to the approach most
  likely to work across machine governance settings. The proposed inspected
  wheel/offline lane above avoids requiring new host services or privileged
  network controls, while explicitly naming its source-only limitation.
  Implementation waits for plan review. No artifact consumer, dependency
  policy, installed runtime or shared service was enabled.

### 2026-10-13 - Journal published; separate obligation-fixture claimant retained

- Journal PR #6582 merged as
  `9cbf0441ebfc351de3b3bc24eb7a4a31579cad27` at
  `2026-10-13T22:37:17Z`. Its final head
  `e0b3c2d040a663b5a00dabe12210dd4e5fa668fb` received Copilot approval
  `5510820616` with zero open findings, the earlier status finding was
  resolved, and required CI `38477048301` passed. This publishes progress,
  not a completed artifact or installer gate; the effort remains Active.
- The four obligation-settlement signatures are tracked by #6587 and the
  automatic signature issues #6589 through #6592. A recent, non-indexed issue
  read exposed #6587's claim and its PR #6588 after earlier indexed searches
  had returned no match. Both precede the later umbrella reservation.
  That reservation was released before PR publication, and no competing
  repair was opened. The earlier claimant retains the four-fixture slice.
- Local complete-record/receiving-config fixtures passed the entire
  obligation-settlement and independent-execution-space portfolio: 122
  tests, with unchanged containment and timeout budgets. Ruff F/E9,
  installer-contract checks (13 plugins) and whitespace checks passed.
  The unsubmitted source is retained pending explicit disposition, not reset
  or marked landed. Its local result does not verify #6588's current head.
- Canonical repair #6588 subsequently merged as
  `117476aa6f005e498a69880352c39ea3c0aeed86` at
  `2026-10-13T22:41:34Z`. With the operator's explicit approval, the duplicate
  local commit was preserved on a backup reference before discarding its
  two unpublished files. The duplicate child then finalized normally and its
  parent obligation settled at rest; no competing implementation was landed.
  Automatic promotion `38479483177` is the next native-evidence candidate.
- Native signing/publication proof still awaits a subsequent genuine
  promotion after the canonical repair's merge. Consumer closure/admission,
  shared-engine consumption, cross-platform clean-room validation, measured
  network/storage behavior and retention remain unresolved. No installed
  runtime or shared service was changed.

### 2026-10-13 - Phase 2 integration released; native signing proof pending

- Slice 5 merged as #6332 (`2cbd4035bd55110ebcaaa237f7a77702263798a7`)
  after required CI passed and the current-head review reported no open
  findings. Its source worktree was finalized.
- Promotion run `38354692556` passed its full validation and merged release
  PR #6480, producing main commit
  `c7fa37e39a7d851390d71cb57afd29a25af2569a`. The workflow and publisher
  blobs at that commit match the final integration implementation.
- That run executed an older default-branch workflow, so its successful
  promotion does **not** prove the newly released native artifact lane.
  Dispatched real promotion run `38365819933` from the new trusted main
  commit. The workflow's single-pending concurrency queue cancelled it
  before any job ran when automatic run `38366908719`, using the same
  trusted workflow commit, replaced it. Follow that genuine promotion
  candidate rather than repeatedly dispatching competing runs. Native
  identity/digest/immutable-retry evidence remains open until the new lane
  produces and verifies its actual outputs.
- Run `38366908719` failed before artifact execution: both standalone index
  jobs rejected the old `agent-index-service` CLI name after the dev service
  move, and two Worktrees handoff test doubles lacked the newly required
  configuration keyword. The latter are already repaired by #6494.
  The index compatibility repair subsequently merged as #6522; #6508 repaired
  the separate packaged resolver diagnostic fixtures. Build/sign/publication
  jobs were skipped, so this run supplies no native artifact evidence.
- After #6522 superseded its index repair, the operator selected an additive
  remainder for #6506: preserve the merged parser/index behavior, add only the
  dispatch alias and retain native layered-dependency execution coverage.
  That narrowed PR merged normally as
  `562c0a8ffd35873b5735e2655ffafa3e535cc43d`, following exact-head approval
  with zero findings and green required CI. Hosted Windows and Linux runner
  contracts both passed. The native fixture explicitly proves an isolated
  parent loads pytest outside its interpreter scheme and executes both real
  aliases in canonical contained environments without installing packages.
- Promotion run `38450328906` passed both standalone index lanes, demonstrating
  recovery of the original alias blocker. Its full Worktrees lane failed
  before artifact execution; diagnosis of that current failure remains
  necessary before the native signing/publication gate can complete.
- The Worktrees failures (#6556/#6557) trace to
  `execution_spaces.registry_for_config` dropping its already resolved
  receiving configuration when loading registry overlays. The bounded repair
  forwards that object through the existing loader keyword without weakening
  scalar-load counts or identity fences. Pre-publication deduplication found
  the independently opened #6563 implementing the same repair; coordination
  now preserves that single canonical PR rather than publishing a competitor.
  Its owner completed exact-head approval and required CI, then merged it as
  `f19bcf09d589438c5297ddda3a664ba4e42232a8`; provider confirmation records
  `2026-10-13T20:56:45Z`. Its source worktree is finalized.
- Supplemental local evidence proves actual overlay parsing, malformed-registry
  refusal and a fresh-process machine getter that loads configuration once.
  Packaged wrapper previews retain the real manifest and canonical assets in
  a bounded fixture, checking every packaged wrapper's exact bytes; both
  platform cases pass without longer deadlines. Separating native explain
  and finalize cases preserves both real Git contracts within their item
  budgets. The rebased test-only follow-up is #6570, with no production repair
  or duplicate mock/fallback change. Its contained batch passed 18 tests,
  including the dedicated warning-adapter tests; the landing fixture isolates
  that unrelated installed adapter rather than invoking it from a synthetic
  worktree. Exact-head Copilot approval `5510141064` reported zero findings,
  there were no unresolved threads, and required CI `38469248189` succeeded.
  The follow-up merged as `13fa71a4c4262f1ae28e23fda8adb91bb6e023cb` at
  `2026-10-13T21:27:31Z`; its source worktree is finalized and its parent
  obligation is at rest.
  The full Windows portfolio remains **incomplete**: its first
  three groups passed, but a later attempt timed out in
  `test_a_commit_after_a_sync_still_counts`, now explicitly tracked as #6568.
  This is not a green portfolio
  claim, and no production authority check, release gate or deadline was
  relaxed. Merge sequencing is coordinated with #6563's owner; the original
  repair claims and separate native timeout remain owned.
- The next genuine automatic promotion is `38468423676`. Its completed
  Worktrees job `115541174026` exposes a different six-case fixture signature:
  launch preflight, project-scoping and local-cache fixtures lack the
  receiving configuration's `machine` field required by the execution-space
  fence. The literal job result is six failures, 588 passes and 11 skips;
  build/sign/publication proof is still blocked. The release owner received
  the exact nodes and traceback before any parallel repair was started.
- The six new signatures are #6571 through #6576. A final posting-race check
  found an earlier active consolidated claim on #6576
  (`6155707847`), published after the initial empty-thread reads. The later
  reservations were explicitly released on all six threads before any source
  edit; the duplicate local task was retired and the untouched source worktree
  finalized. The existing claimant retains this fix-forward slice. No second
  repair PR or relaxed release gate was created. Owner coordination and the
  native artifact proof remain open.
- Independent fixture repair #6578 subsequently merged as
  `ea1a1ccd6be92a6335fb544ec40d245875a48ecd` at
  `2026-10-13T21:48:17Z`. The earlier claimant's supported publication flow
  detected that substantive overlap and did not publish a competitor.
  Automatic promotion run `38474138013`, started at
  `2026-10-13T21:55:19Z`, is the next native-evidence candidate; it runs the
  trusted workflow at `9c4d6acade6468e8220692194a62009e1b5ef4e4`.
  Its initial gate and full-tree guards passed, but the completed Worktrees
  job `115562509623` failed at `2026-10-13T22:06:06Z`: four
  `test_obligation_settlement.py` fixtures omit `record.machine` before the
  execution-space mutation fence. That group reports four failures, 422
  passes and five skips. The earlier six-case group is no longer the reported
  blocker; these separate parent-settlement fixtures now block native
  signing/publication proof. Deduplication and ownership coordination precede
  any test-only fix-forward, with the production fence unchanged.
- Consumer entry-point review confirms that the shared installer engine
  currently supplies resilient uv/venv and deployment helpers, not a
  dependency-admission path. Existing governed-feed trust discovery and
  protected named-index configuration are reusable, but an online
  single-index resolution is insufficient evidence: transitive wheel metadata
  can still introduce a direct URL before a post-resolution check runs.
  First-party promotion metadata already rejects direct runtime references;
  the consumer's third-party closure needs an acquisition-time boundary,
  rather than claiming a post-compile URL check prevents those downloads.
  No new installer path or dependency policy was enabled by this review.
- This is released source, not a claim of local runtime rollout or installer
  artifact consumption. Governed-feed closure/admission, shared-installer
  consumption, platform/clean-room evidence and retention remain open.

### 2026-10-12 - Phase 2 slice 5: composed promotion artifact integration

- Slice 4 merged as #6318 (`1703cc42bf8c23182f6a9793d14bd4d56b6d4228`).
  Its final current-head review approved with no open or previously missed
  findings; all five threads were resolved and required CI passed.
- Added an explicit non-pushing preparation path that exports first-party
  bundles from the actual bumped/materialized candidate, using a second
  disposable checkout so backend residue cannot enter the promotion tree.
- The promotion workflow builds/signs separately from `main-promotion` and
  its release PAT. Both the transfer index and every bundle receive native
  GitHub provenance attestations. Verification constrains repository,
  workflow path/digest, source ref/digest and hosted-runner identity, using
  the read-only workflow token rather than requiring new PAT permissions.
- The release writer validates the same dev/main/content-tree and complete
  project set before candidate push, then rechecks the actual merged commit
  before publishing content-addressed assets under plugin/version releases.
  Existing assets are never clobbered. Failed transfer/signing/builds block
  promotion and enter the existing failure reporter.
- Local validation: 379 combined promotion/builder/resolver cases passed,
  including real Git composition and a real candidate subprocess exporting
  two first-party sets through one shared lock without source-tree pollution.
  Touched lint, headless-launch and module-size guards pass.
  Hosted fresh-toolchain/wheel-bundle smoke and actual attestation/release
  evidence remain to be recorded. Managed-device public installation was not
  run; consumer clean-room/install/rollback paths are unchanged and belong
  to Phase 3. Native OIDC signing can only be proved by the trusted
  default-branch promotion job after this workflow reaches that branch.
- Hosted Windows CI caught a fixture-only dependency on an ambient Git
  identity during `commit-tree`. The shared promotion fixture now sets its
  own repository-local identity, and the new contract suite disables
  global/system Git configuration to prove it is independently runnable.
  Production promotion already configures its own job-local identity.
- Hosted real-wheel smoke then caught a manifest-boundary mismatch:
  wheel digests include the builder's `sha256:` prefix, while bundle-file
  transfer digests are bare hex. The bundler now checks the actual wheel
  shape, and fixtures use that same shape with a negative bare-digest case.
- Review follow-through: mirrored the established `tomli` fallback and
  chunked SHA-256 pattern for the Python 3.10 floor. CI exercises real
  import/parsing/hash/export behavior on 3.10. The effort index now agrees
  with Active status; the plan distinguishes implemented pipeline/trust
  work from its still-open native-signing/release validation gate.
- Fast hosted composition exposed a real two-phase tag collision:
  preparation and validation can produce the same commit within one second.
  Preparation now creates no tag/ref; only the subsequent ordinary promotion
  creates its tag. The real subprocess regression checks this boundary.
  Dependency closure/admission, shared-installer consumption, the full
  consumer/platform matrix and durable retention remain open.
- The final integration review found two trust-boundary defects before merge.
  Candidate execution now runs with read-only contents permission in its own
  build job; a fresh default-branch-only signer never imports candidate code
  or runs build backends. Its trusted, non-extracting archive validator checks
  schema-3 identity, the exact declared first-party wheel member set, regular
  member types, bounded uncompressed sizes and every wheel digest before
  signing. The same validator runs before promotion and publication, so an
  attacker-controlled outer ZIP digest cannot conceal malformed contents.
  Focused regressions cover archive mutations with recomputed outer digests
  and a real validator subprocess that must not import candidate tooling.
- A subsequent review tightened this to the complete schema-3 contract:
  trusted validation requires payload hash, aggregate/per-wheel tags,
  first-party source paths, generator, exact toolchain pins and canonical
  source/interpreter provenance. It independently recomputes the lock and
  artifact IDs using existing builder helpers without resolving a toolchain
  or executing a candidate/backend. Fixtures now use complete manifests.
  The publication decision above now names content-addressed bundles rather
  than its superseded fixed per-wheel asset format.
- Source provenance is now independently bound, not merely well-shaped:
  the signer recomposes the exact dev/main candidate with trusted default-
  branch versioning/materialization/projection tools, never importing the
  candidate's own scripts. Trusted discovery checks the declared source
  closure and each distribution/version, and rehashes the composed payload.
  This uses the bumped/materialized candidate rather than raw dev bytes,
  which deliberately differ. Before release writes, publication repeats the
  check against the actual merged tree. Regressions poison candidate
  composition modules and reject changed sources or invented library labels.
- Required CI against the moving dev merge baseline exposed a guard-fixture
  leak: partial-publication dispatch mocked pushes but not the newer
  destination-snapshot Git reads, trying to run Git in the fictional
  `fixture` directory. The in-process guard now supplies bounded synthetic
  remote/config reads while preserving all four recovery-dispatch assertions;
  its isolated runner passes all 21 cases. No production publication logic
  was relaxed.
- The same review's previously-missed Medium finding identified nondeterministic
  ZIP headers under content-addressed filenames. Bundles now sort members and
  manifest wheel records, use fixed timestamps/permissions, and store already-
  compressed wheels without recompression. Identical input bytes remain
  identical despite changed clocks, mtimes, permissions or wheel-record order,
  avoiding a spurious immutable-asset collision on an unchanged rebuild.
- Wheel trust now inspects actual package bytes rather than only declared
  filenames/digests: each nested ZIP requires matching WHEEL generator/tags,
  METADATA distribution/version, safe members and a complete verified RECORD.
  Fixtures are real minimal wheels; opaque bytes, forged metadata, unsafe
  members and broken RECORDs fail before signing/publication.
- Release visibility and tag binding are explicit: draft releases fail,
  annotated/lightweight tags resolve through a bounded reader, and a new
  release's tag is rechecked before a separate asset upload. Existing stable
  plugin/version tags can remain at an older shipped ancestor only when
  their exact first-party source closure and payload still match. Requiring
  every unchanged version tag to point to each latest global promotion would
  contradict the chosen stable-tag/content-addressed-rebuild contract.
- The native Python 3.10 hosted lane caught a compatibility defect in nested
  ZIP verification: that version's SpooledTemporaryFile lacks the seekable
  interface zipfile requires. Wheel bytes now stream into a standard
  TemporaryFile, keeping memory bounded and preserving the real seekable
  file contract on the supported floor.
- The final payload-binding review separated two previously independent
  truths: a source hash and a valid wheel can both be genuine while the
  wheel's installed code is not from that source. Trusted signing/publication
  now compares every payload-file hash with candidate source, requires a
  complete Python module set and declared package data, and derives generated
  entry points from project declarations. The static mapper covers existing
  src packages and declared flat modules; unsupported generated/compiled
  outputs fail closed pending a verified mapping. A separate bounded test
  component covers exact/changed/injected/missing code/data, generated metadata,
  and a fully self-consistent forged wheel that must fail before any release
  API call. Linux, Windows and the native 3.10 CI selectors include it.
- Runtime metadata is source-bound too: trusted validation derives
  Requires-Dist, Requires-Python and normalized extras from static project
  declarations, including optional-dependency markers. Direct URLs and
  dynamic runtime declarations fail rather than bypassing consumer feed
  admission. A hash-pinned, long-seasoned packaging wheel supplies the
  standard PEP parser in isolated hosted validator venvs; provisioning runs
  without release authority and never changes managed-device feed policy.
  The final documentation-impact description now includes the isolated
  agent-worktrees guard-fixture repair and its mandatory changefile.
- The next review tightened operational failure boundaries: missing or
  unreadable wheel inputs report structured bundling errors, and the build
  CLI creates a missing output directory while refusing occupied/invalid
  destinations. Publication verifies the index attestation first, reuses the
  trusted archive validator to require its exact subject set, then verifies
  only those referenced bundles. Extra, missing or unsafe subjects fail
  before bundle verification. The complete artifact suite passes 159 tests;
  native OIDC/publication evidence remains an outstanding validation gate.

### 2026-10-12 - Phase 2 slice 4: explicit public build-toolchain integration

- The default API/CLI path remains governed-only and fails without an
  affirmatively trusted feed. Public promotion runners can explicitly select
  `seasoned-public`; no failure ever switches between policies.
- Public exact pins share one metadata clock and install as binaries from one
  sanitized explicit index. The resolver and existing build-requirement gate
  reject incompatible or insufficient pins without relaxing seasoning.
- Both policies use the existing staging/atomic publication and concurrent
  reuse machinery. Public markers and schema-3 manifests name the real source
  policy; policy, seasoning, pins, and resolved interpreter participate in
  reuse and artifact identity. Reused public pins are rechecked.
- Extracted the CLI/source-policy concerns instead of crossing the module-size
  cap. `docs/pipelines.md` describes the standalone contract. Promotion
  invocation, signing/publication, dependency-closure admission, and verified
  installer consumption remain open.
- Validation: existing builder/resolver contracts plus focused public-policy
  regressions; path-scoped hosted smoke exercises a fresh public toolchain and
  real wheel builds sharing one lock. Public-mode package installation is not
  run on a managed device. Full installer clean-room and external consumption
  matrices remain owned by later phases, which change those paths.
- Review follow-through: schema-3 records reject caller-supplied locks lacking
  valid source/interpreter provenance before wheel building, not merely after
  resolution. Both fixture locks and negative regressions exercise this rule.
  Governed records also reject noncanonical extra fields before serialization,
  including non-JSON values, with an explicit artifact-build error.
  Public hash arrays must be sorted and unique, preserving a single canonical
  identity for each eligible digest set.
  The API uses an omitted-seasoning sentinel, so even an explicit seven-day
  argument is rejected in governed mode rather than silently ignored.
- Age-floor race follow-through: snapshot-qualified file SHA-256 hashes travel
  with exact pins into `uv pip install --require-hashes`. A later upload to the
  same version cannot supply unseasoned bytes; unknown hashes and unpinned
  transitive dependencies fail before publication. File hashes also bind reuse
  and artifact provenance. A real offline uv regression proves rejection of a
  same-version wheel absent from the eligible hash snapshot.

### 2026-10-10 - Phase 2 slice 3: seasoned public-PyPI version resolution for public CI runners

- Identified and resolved a real infrastructure conflict before wiring
  `build_python_artifacts.py` into the actual promotion pipeline (the next
  item in Phase 2's checklist): `resolve_toolchain_lock` requires an
  affirmatively trusted GOVERNED feed and fails closed without one -- by
  design, and correct for every other caller of this tool (a managed
  machine, always governed-feed-reachable) -- but `validate-and-promote.yml`
  runs on **public GitHub-hosted runners**, which have no network path to
  a consumer's private governed feed.
  Raised this to the operator rather than silently picking a resolution
  myself. Decision: the public runner resolves the build toolchain
  (`setuptools`/`wheel`/`packaging` -- build tooling, not a plugin's own
  distributed runtime dependency closure) through **public PyPI directly**,
  but pinned to a **seasoned** version (at least a configurable minimum age
  old, never unqualified "latest") specifically to approximate what a real
  governed feed would likely already carry by the time a managed device
  actually consumes a release built this way -- never an exact substitute
  for querying a real governed feed directly (that stays Phase 3's
  consumer-side install-time design, which has its own real feed to query).
- Implemented `tools/seasoned_public_feed.py`:
  `resolve_seasoned_public_version(package, *, min_age_days=7, now=None,
  fetch=...)` queries PyPI's JSON API (`https://pypi.org/pypi/<package>/json`)
  and returns the newest release whose NEWEST uploaded file is at least
  `min_age_days` old, excluding any release PyPI reports as yanked or that
  parses as a pre/dev release. `min_age_days=7` is a deliberately modest
  default floor for the toolchain specifically -- not derived from Phase 1's
  own measured per-package lag (0 to 65+ days across just 3 dependencies of
  one plugin), which Phase 1 itself found too package-specific to
  generalize into one constant; this is a cheaper, narrower approximation
  for foundational packaging tooling only.
- Deliberately stdlib-only (`urllib.request`, no third-party `packaging`
  import): `build_toolchain_lock.py` already applies this exact constraint
  to itself (`_assert_toolchain_satisfies_build_requires`'s own
  `packaging`-dependent logic runs as an inline script executed THROUGH the
  locked toolchain venv's own interpreter, never imported into the host
  process, so this tool keeps working on a genuinely clean machine with no
  `packaging` installed anywhere yet) -- this module honors the same rule,
  via a narrow, self-contained `_parse_release_version` (recognizes only a
  clean numeric release segment with an optional PEP 440 epoch and/or
  stable `.postN` suffix; anything else, including every genuine pre/dev
  release, is excluded rather than guessed at).
- Age is measured from a release's NEWEST uploaded file, not its earliest
  -- this resolver returns a bare version, not a pinned exact file hash,
  so a later install could select whichever file ends up published for
  that version, including one added after the fact; every file must clear
  the age floor for the seasoning guarantee to actually hold. The real
  network fetch is isolated behind an injectable
  `fetch` parameter so tests exercise the actual selection logic against
  fixed, synthetic responses rather than real (slow, flaky, not
  reproducible) calls to pypi.org.
- Resolver regression coverage (`tools/test_seasoned_public_feed.py`): newest-seasoned
  selection (including a stable `.postN` release), yanked/pre-release
  exclusion (including when they'd otherwise be the newest-and-old-enough
  candidate), newest-file age measurement, the exact min-age-days
  boundary, empty/no-qualifying-release and malformed-JSON/wrong-root-
  shape/missing-`releases`-key/offset-less-timestamp/negative-min-age-days
  fail-closed paths, HTTP/URL error wrapping, a naive (non-timezone-aware)
  `now` rejection, the real `_default_fetch`'s request/timeout
  construction (stubbed at `urllib.request.urlopen`, never touching the
  real network), and `_parse_release_version`'s own parametrized
  accept/reject cases. `ruff check` and `tools/check-module-size.py` both
  pass; no changefile required (this diff touches no `plugins/<name>/`
  tree).
- **Review round found 5 real issues, all fixed before merge:** (1) the
  version parser rejected stable `.postN` releases along with genuine
  pre/dev ones, even though the resolver's own contract only excludes
  pre/dev -- extended the parser to accept an optional `.postN` suffix,
  ordered so a bare release sorts before its own post release. (2) a
  negative `min_age_days` silently disabled the seasoning control entirely
  (and could admit a future-dated upload) -- now rejected up front. (3) a
  non-object JSON root (e.g. a bare list) raised `AttributeError` instead
  of the documented `SeasonedVersionError` -- fixed by checking the root's
  type before calling `.get()` on it. (4) an offset-less upload timestamp
  parsed successfully via `datetime.fromisoformat` but then raised an
  uncaught `TypeError` when compared against the timezone-aware `now` --
  now treated as a malformed timestamp (any file with one disqualifies the
  whole version, never computed from only the files that happened to
  parse). (5) **the most significant catch:** age was being measured from
  a version's EARLIEST file, but this resolver returns a bare version
  string, not a pinned file hash -- a version could look seasoned while
  quietly carrying a brand-new file added after the fact, which a later
  install could select. Switched to measuring from the NEWEST file (every
  file for a version must clear the age floor), updated the docstrings,
  and inverted the test that had codified the old (incorrect) behavior.
- **Second review round found 1 more real issue:** release-segment
  comparison was done on RAW tuples without PEP 440's trailing-zero
  normalization ("1.0" == "1.0.0" == "1" -- a trailing `.0` is never
  significant), so e.g. seasoned `1.0.0` and `1.0.post1` would wrongly
  rank the base release above the post release (`(1, 0, 0) > (1, 0)` as
  plain tuples, even though a post release is newer than its own base
  release under PEP 440). Fixed by stripping trailing zero elements from
  `release_segments` inside `_parse_release_version` itself, so every
  caller gets canonical, directly-comparable tuples; added both a direct
  equivalence-class test and the exact mixed-spelling integration
  regression case the review named.
- **2026-10-12 review follow-through:** validate distribution names before
  any request and normalize them using PEP 503 name normalization, preventing
  path/query/fragment characters from changing the request target. Corrected
  the candidate-key type to include the post-release component. Response-read
  timeouts and malformed Unicode now raise `SeasonedVersionError` with their
  original cause. The existing trailing-zero normalization already addresses
  the carried-over sorting finding. All 49 collected resolver cases pass,
  including real response-read failure handling through the fetch helper;
  touched Python lint passes. Test-count descriptions now refer to coverage
  rather than a count that becomes stale with each review round.
- **2026-10-12 required-CI follow-through:** the artifact-builder path
  gate now includes both resolver files and runs their suite alongside the
  existing builder suite. Age settings must be non-negative integers;
  NaN, infinity, floats, strings and booleans are rejected before fetching.
  The combined lane exposed four Windows fixture failures: drive colons
  were being split as POSIX XDG separators, and root-relative paths then
  resolved on the checkout's drive rather than the temporary drive. The
  fixtures now select the temporary drive and omit drive prefixes from
  their simulated POSIX paths, without changing production feed discovery.
  All 255 combined cases pass locally (56 resolver cases); touched Python
  lint passes. Guiding Intent, the original Request's clarification,
  build-hermeticity policy and umbrella issue #4876 now consistently scope
  the approved public-feed exception to promotion build tooling only.
- **2026-10-12 response-contract follow-through:** truncated HTTP responses
  and connection-reset failures are wrapped with their original cause, alongside
  the existing timeout handling. A file is admitted only when its `yanked`
  field is exactly boolean `False`; missing and wrong-type metadata disqualify
  the whole version. Regression cases exercise response-read failures through
  the real fetch helper and mixed valid/malformed file lists. The earlier
  required-CI finding is already addressed by commit `7364f5232`: both resolver
  paths are in the artifact-builder gate and its test invocation includes the
  resolver suite.
- **2026-10-12 hosted-CI detour:** run `38225329693` exposed a
  Codespaces relay-discovery fixture race: the dead-port probe closed its socket
  before the live relay started, so that relay could inherit the same port.
  Discovery then correctly preferred the newer mapping, but the test mistook it
  for adopting a dead endpoint. The test now holds a bound, non-listening socket
  throughout discovery and asserts its port differs from the live relay.
  The real Bash/Node discovery regression passes under the contained Windows
  runner; a mandatory Codespaces patch changefile accompanies the fixture fix.
  No production relay behavior, assertions, timeouts or retry budgets changed.
- **2026-10-12 Lite-review refinements:** equivalent supported version
  spellings now use their original string as a deterministic secondary sort
  key, rather than depending on response order. `URLError`-wrapped timeouts
  preserve the dedicated timeout diagnostic and original exception cause.
  Clarified the relay fixture's actual allocation order and extracted the
  repeated POSIX-XDG test-path conversion. All 265 combined artifact/resolver
  cases pass locally; the latest resolver has 66 cases. No assertions or budgets
  were weakened.
- **2026-10-12 sibling-fixture follow-through:** moved non-listening-port
  reservation into one context-managed helper used by both Python and wrapper
  discovery, plus the direct dead-endpoint probe. All fixtures retain the
  reservation through probing; the Python discovery case asserts neither live
  relay owns the reserved port. All eight real relay-liveness cases pass under
  the contained Windows runner, with assertions and timeout bounds preserved.
- **Still open (this effort's own next slice):** actually wire this
  resolver into `resolve_toolchain_lock`/`build_python_artifacts.py`'s CLI
  (a caller-selectable "seasoned public" mode, distinct from and never
  silently substituting the existing governed-feed-only default), then wire
  THAT into a new `validate-and-promote.yml` job that builds, attests
  (`actions/attest-build-provenance`, in a job scoped with only
  `id-token: write`/`attestations: write`/`contents: read` -- never
  `APERTURE_RELEASE_TOKEN`, per the Trust root/Credential separation Open
  Design Questions below), and hands the result to `promote` for
  publication as a GitHub Release asset -- mirroring the existing
  coverage-baseline download/gate/publish pattern already in that
  workflow's `promote` job.

### 2026-10-02 - Phase 2 slice 2: shared build-toolchain lock

- Implemented the second Phase 2 slice: resolved the Build hermeticity
  Open Design Question's remaining gap -- every wheel `build_python_artifacts.py`
  builds is now built `uv build --wheel --no-build-isolation` against ONE
  pinned `setuptools`/`wheel` venv, resolved by the new
  `resolve_toolchain_lock(venv_dir, *, python=None)`, instead of `uv`'s
  normal per-wheel isolated PEP 517 build (which silently resolves
  "whatever satisfies the open-floor `requires` today," unrecorded and
  unreproducible run-to-run).
- `resolve_toolchain_lock` creates (or, if `venv_dir` already holds a venv
  from an earlier call, reuses) one venv, installs `setuptools`+`wheel`
  into it via `uv pip install` (governed-feed-only, like every other `uv`
  call in this script), and reads back the EXACT installed versions via
  the venv's own `importlib.metadata`. A caller shares one lock across an
  entire promotion run by passing the SAME `--toolchain-venv` path to every
  per-plugin CLI invocation in that run -- this tool still builds one
  plugin per process invocation; sharing happens by venv reuse, not by
  batching multiple plugins into one call.
- Added `ToolchainLock` (`generator`/`lock_id` properties) and verified,
  per wheel, that its actual `dist-info/WHEEL` `Generator:` line matches the
  locked toolchain's exactly -- a mismatch (meaning `--no-build-isolation`
  did not really use the pinned venv) fails the build closed rather than
  silently recording a drifted toolchain.
- **Manifest schema bumped to version 2:** `build_toolchain` is now a
  structured record (`{"packages": {"setuptools": "...", "wheel": "..."},
  "lock_id": "sha256:..."}`) describing the one lock every wheel in the set
  was built against, replacing schema version 1's ad hoc list of per-wheel
  `Generator:` strings gathered after the fact; `lock_id` (not the old
  generator-string list) now folds into `artifact_id`.
- `build_plugin_artifacts` gained a `toolchain: ToolchainLock | None`
  parameter: when omitted (today's CLI default without `--toolchain-venv`),
  it resolves its own disposable, single-invocation lock internally (still
  a real, pinned, non-isolated build -- just not shared with any other
  call) and tears down the disposable toolchain venv before returning.
- Also added `_governed_feed_configured`/`resolve_toolchain_lock`'s own
  governed-feed-only enforcement (an automated review finding on this
  slice's PR, refined across two rounds): without it, a runner with no
  configured package index at all would let `uv pip install setuptools
  wheel` silently resolve from public PyPI, violating the effort's
  explicit prohibition (umbrella issue #4876). The check specifically
  validates the EFFECTIVE DEFAULT index, not merely "some index is
  configured somewhere": `UV_INDEX` (plural) and a plain `[[index]]` table
  without `default = true` only add a SUPPLEMENTAL index (`uv` still falls
  back to public PyPI for the default), so neither satisfies the gate; and
  an explicit default that just points at `pypi.org`/`pypi.python.org`
  itself is rejected too. Only `UV_DEFAULT_INDEX`/`UV_INDEX_URL`, the
  legacy `index-url` key, or an `[[index]]` entry with `default = true`
  (and a genuinely non-public URL) satisfy it. Reads configuration only,
  never a hardcoded feed URL (this repo stays feed-neutral; see
  `tools/check-feed-neutrality.py`).
- A second review round also found that `resolve_toolchain_lock`'s venv-
  reuse check (`venv_python.is_file()`) treated interpreter EXISTENCE as a
  completion signal: if `uv venv` succeeded but `uv pip install` failed or
  was interrupted, the shared `--toolchain-venv` path would permanently
  look "already built" to every later retry, which would skip straight to
  the (forever-failing) version query -- poisoned until someone manually
  deleted it. Fixed by building into a sibling staging directory and
  publishing it into the real `venv_dir` via a single atomic rename ONLY
  after both `uv venv` and `uv pip install` succeed; a retry after any
  earlier failure finds no `venv_dir` at all and redoes both steps.
- 26 new unit tests (90 total): `ToolchainLock` properties,
  `resolve_toolchain_lock` (venv creation + install, venv reuse/skip,
  venv/install/query failures, malformed-JSON and missing-package fail-
  closed cases, the governed-feed-unconfigured refusal, and recovery from
  a prior interrupted setup), the governed-feed-detection helper itself
  (default-index env vars vs. supplemental-only `UV_INDEX`, `index-url`
  vs. supplemental-only `[[index]]` tables, explicit-public-PyPI rejection,
  both platforms, and a malformed-`uv.toml` fail-closed case),
  `build_wheel`'s `--no-build-isolation`/`--python` command construction
  when a toolchain is given (and that a stray `python=` argument is
  ignored in that case), the generator-mismatch fail-closed path, the
  disposable-lock-resolution-and-cleanup path, and that no staging
  directory is left behind after a successful resolve. All existing tests
  updated to pass an explicit fake `ToolchainLock` (or stub the governed-
  feed check) so no unit test invokes the real `resolve_toolchain_lock`
  (which shells out to `uv`).
- A fourth review round found 4 more real issues against this same slice:
  (1) the governed-feed check's user-level `uv.toml` fallback ignored
  `UV_CONFIG_FILE`'s EXCLUSIVITY in `uv`'s own config resolution -- when
  set, `uv` reads ONLY that exact file, skipping its normal discovery
  entirely (the same exclusivity `plugins/agent-worktrees/scripts/install.sh`
  already handles) -- so a governed user-level `uv.toml` that `uv` itself
  is NOT reading could still satisfy the gate; fixed by making
  `_effective_uv_toml_candidates` resolve to exactly `[UV_CONFIG_FILE]`
  when set, never additionally the user-level path. (2) the public-host
  blocklist omitted `test.pypi.org`, so `UV_DEFAULT_INDEX=https://test.pypi.org/simple`
  passed the gate despite being a public hosted index; fixed by adding it
  alongside `pypi.org`/`pypi.python.org`. (3) `resolve_toolchain_lock`'s
  "publish via rename" step unconditionally deleted any pre-existing
  `venv_dir` first -- two concurrent invocations sharing the same
  `--toolchain-venv` path could both pass the initial absence check, and
  the second would then delete the first's ALREADY-published, possibly
  in-use venv; fixed by never pre-deleting the destination and instead
  catching the `OSError` a rename onto an existing non-empty directory
  raises, discarding the losing publisher's own staging copy and
  deferring to whichever publisher's venv is already there. (4) installing
  bare `setuptools`/`wheel` names enforced no relationship to any specific
  source's own declared `[build-system].requires` floor -- a lagging
  governed feed could resolve a version below what a source itself
  declares it needs (e.g. `setuptools>=84.0.0`), and `--no-build-isolation`
  can never substitute a different version to compensate; fixed by
  `_assert_toolchain_satisfies_build_requires` (using `packaging.requirements`/
  `packaging.version`, already a dependency used elsewhere in `tools/`),
  checked in `build_wheel` before every build when a toolchain is given,
  evaluating applicable environment markers and failing closed on an
  unparseable requirement or an insufficient locked version. 10 more unit
  tests (100 total) covering all four fixes. Re-verified for real:
  `agent-bridge` still builds correctly end-to-end with the full set of
  checks active.
- A fifth review round found 2 more real issues: the governed-feed check
  was a DENYLIST (reject only `pypi.org`/`pypi.python.org`/`test.pypi.org`,
  accept anything else), which would silently treat an arbitrary untrusted
  index (e.g. a public mirror under a different hostname) as "governed"
  just because it isn't one of those three names -- fixed by replacing it
  with an ALLOWLIST: a new, machine-local-only
  `BUILD_PYTHON_ARTIFACTS_TRUSTED_INDEX_HOSTS` environment variable (a
  comma-separated hostname list) is now the sole source of trust --
  nothing is considered governed unless this machine's own environment
  affirmatively lists its host, even if the effective default index looks
  perfectly reasonable. **This is a breaking operational change**: any
  machine that was relying on this tool must now also set this variable
  to its own governed feed's hostname, or every `resolve_toolchain_lock`
  call fails closed. Also, `_assert_toolchain_satisfies_build_requires`
  evaluated PEP 508 markers via `Marker.evaluate()` with no `environment`
  argument, which evaluates against the Python process running this
  SCRIPT, not the interpreter actually locked into `toolchain.venv_python`
  -- if `--python` ever selects a different interpreter, a conditional
  build requirement could be skipped or enforced incorrectly. Fixed by
  adding `ToolchainLock.marker_environment` (cached, queried once via a
  tiny stdlib-only script run THROUGH `toolchain.venv_python` itself,
  returning the same keys `packaging.markers.default_environment()` would)
  and passing it to every `Marker.evaluate(environment=...)` call. 6 more
  unit tests (106 total). Re-verified for real (with the new trust-policy
  variable set to this machine's actual governed-feed host) that
  `agent-bridge` still builds correctly, and confirmed the tool now fails
  closed with a clear error when that variable is unset.
- A sixth review round found one more real issue: the marker-environment
  query script computed `implementation_version` from
  `platform.python_version()`, but PEP 508's `implementation_version` is
  properly `sys.implementation.version` (formatted the same way
  `packaging.markers`' own internal `format_full_version` helper does) --
  these coincide on CPython but diverge on alternative implementations
  (e.g. PyPy), where a marker keyed on `implementation_version` could
  silently take the wrong branch despite the fix claiming to evaluate
  against the actually-locked interpreter. Fixed by computing it from
  `sys.implementation.version`'s own `major.minor.micro` (+ a release-
  level/serial suffix for a non-final release) inside the query script
  itself. 1 more unit test (107 total), running the real query script
  end-to-end against the actual interpreter to prove the computed value
  matches `sys.implementation.version` rather than `platform.python_version()`.
- A seventh review round found `tools/build_python_artifacts.py` had grown
  to 1,406 lines across this slice's rounds, exceeding
  `tools/check-module-size.py`'s 1,000-line cap for new/unbaselined files
  -- a real CI gate that would have failed this PR. Split the build-
  toolchain-lock/governed-feed-trust logic (`ToolchainLock`,
  `resolve_toolchain_lock`, the governed-feed trust gate, the marker-
  environment query, and the build-requires enforcement helpers) into a
  new `tools/build_toolchain_lock.py` module (initially 485 lines, now
  609 lines after subsequent review-round fixes; both files have stayed
  under the cap throughout), re-imported and
  re-exported by `build_python_artifacts.py` (968 lines now) so its own
  public API and every existing test's `bpa.<name>` access pattern stayed
  unchanged. One real fix the split itself surfaced: `_governed_feed_configured`
  is now called from inside `build_toolchain_lock.py`'s own module, so a
  test that monkeypatched it via the `bpa` re-export no longer took effect
  there (Python resolves a free variable via the DEFINING module's own
  globals, not the importer's) -- updated the two affected tests to patch
  the real defining module instead. Confirmed `tools/check-module-size.py`
  now passes for this diff.
- An eighth review round found 5 more real issues: (1) the governed-feed
  gate only validated the EFFECTIVE DEFAULT index, but `uv pip install`
  can also consult SUPPLEMENTAL indexes (`UV_INDEX`, or a plain `[[index]]`
  entry with no `default = true`) -- a trusted default alongside an
  untrusted supplemental index passed the gate while the actual install
  could still source packages from the untrusted one. Fixed by pinning
  the install to EXACTLY the one validated URL (`uv pip install
  --no-config --index-url <validated-url>`, with `UV_INDEX`/
  `UV_INDEX_URL`/`UV_DEFAULT_INDEX`/`UV_CONFIG_FILE` stripped from its own
  subprocess environment) instead of merely confirming "some index looks
  fine" and trusting `uv`'s own ambient config to pick the real one used.
  (2) the staging directory name was unique only per PID, so two threads
  in the same process sharing a PID could collide and mutate each other's
  in-progress venv -- fixed with `tempfile.mkdtemp` under `venv_dir.parent`
  for genuine per-call uniqueness. (3) a rename failure during publish was
  unconditionally swallowed as if a concurrent winner always existed --
  a genuine permission/filesystem/invalid-destination error with no real
  winner present would fall through to a later crash launching a
  nonexistent interpreter; fixed to confirm the destination genuinely
  exists before treating the failure as benign, otherwise re-raising as
  `ArtifactBuildError` with the original cause. (4) a documentation-
  process finding: the prior Journal entry's arithmetic was wrong (100 + 8
  ? 106; corrected to 100 + 6 = 106, matching the real measured count).
  (5) the new module's own docstring baked in a PR/review-round reference
  -- corrected to describe only the timeless technical reason for the
  split, per `CONTRIBUTING.md`'s "describe current state, not review
  history" rule. 4 more unit tests (110 total). Re-verified for real:
  `agent-bridge` still builds correctly with the install now explicitly
  pinned to this machine's governed index.
- A ninth review round found 3 more real issues: (1) `_is_public_pypi_url`/
  `_url_host`/`_trusted_index_hosts` compared hostnames without
  normalizing a legally-trailing root dot (`pypi.org.` is DNS-equivalent
  to `pypi.org`, but a raw string comparison treated them as different),
  letting that spelling bypass the public-PyPI denylist -- fixed with a
  shared `_normalize_hostname` helper applied consistently everywhere a
  hostname is compared. (2) `--no-config` only disables config FILES --
  `uv` still honors `UV_EXTRA_INDEX_URL`/`UV_FIND_LINKS` from the
  environment (confirmed common on this repo's own clean-room runners),
  either of which could still supply `setuptools`/`wheel` from an
  unvalidated source despite the explicit `--index-url`; fixed by adding
  both to the stripped-variable list alongside the four already removed.
  (3) `_assert_toolchain_satisfies_build_requires` looked up
  `toolchain.packages.get(req.name)` directly, but PEP 508 names are
  case-insensitive while `Requirement.name` preserves the source's own
  literal spelling (`Setuptools>=90` would miss the lowercase `setuptools`
  lock entry); separately, a genuinely applicable requirement for a
  package this toolchain does NOT lock at all was silently treated as
  satisfied, even though `--no-build-isolation` means nothing installs it
  automatically. Fixed by canonicalizing both sides via
  `packaging.utils.canonicalize_name` before lookup, and failing closed
  (not skipping) when an applicable requirement names an unlocked
  package. 6 more unit tests (113 total); re-verified for real against
  `agent-bridge`.
- A tenth review round found 6 more real issues, several genuinely
  severe: (1) the default (no `--toolchain-venv`) CLI path passed
  `tempfile.TemporaryDirectory()`'s own path directly to
  `resolve_toolchain_lock`, but that directory already exists the moment
  `TemporaryDirectory()` is constructed -- `resolve_toolchain_lock`
  publishes by renaming a staging dir ONTO its given path, which POSIX may
  allow onto an empty directory but Windows `Path.rename()` always
  refuses outright. This meant the tool's own default, flag-less CLI usage
  was completely broken on Windows -- never caught because every real
  smoke test so far explicitly passed `--toolchain-venv`. Fixed by passing
  a non-existent child (`toolchain_root / "venv"`) instead. (2) the `uv
  venv` subprocess still inherited an ambient `UV_VENV_SEED`, which can
  make `uv venv` itself pre-install `setuptools`/`wheel`/`pip` from
  whatever ambient (unvalidated) source it would otherwise use -- the
  later bare `uv pip install setuptools wheel` could then see the
  unconstrained requirement already satisfied and leave that untouched,
  silently bypassing the validated index entirely. Fixed by computing one
  sanitized environment (now also stripping `UV_VENV_SEED`) and passing
  `--no-config` to BOTH the `uv venv` and `uv pip install` calls, not just
  install. (3) `_assert_toolchain_satisfies_build_requires` needs the
  third-party `packaging` library, which this repo declares nowhere as a
  real dependency (present today only transitively via `pytest`) -- a
  genuinely clean machine running this CLI directly would hit a bare
  `ModuleNotFoundError`. Resolved pragmatically for now: catches the
  import failure and fails closed with an actionable message; declaring/
  bootstrapping a real dependency (or performing this check inside the
  already-governed toolchain venv instead) is named as a deliberately
  deferred follow-up, not silently left unaddressed. (4)
  `_effective_uv_toml_candidates` only ever checked the user-level
  `uv.toml` path, missing system-level config entirely
  (`%PROGRAMDATA%\uv\uv.toml` on Windows; `/etc/uv/uv.toml` and
  `/etc/xdg/uv/uv.toml` on POSIX) -- a machine whose trusted governed
  default is configured at one of those levels (this repo's own
  `install.ps1`/`install.sh` already account for exactly these paths)
  would be wrongly rejected as unconfigured; fixed by checking all of
  them, in `uv`'s own precedence order. (5) this effort's own 113 trust/
  concurrency/cross-platform regression tests were never wired into any
  CI workflow, so they gated nothing; added a required
  `tools/test_build_python_artifacts.py` step to `ci.yml`. (6) a
  documentation-process finding: the Journal's own module-size record
  (485 lines) had gone stale as later rounds grew the file further;
  corrected to note both the original and current (609-line) sizes. Also
  discovered and fixed, independent of review feedback: this Journal's
  own directional-arrow corruption (flagged as already-resolved by
  several prior review rounds) had actually been silently REINTRODUCED
  by this session's own SSH-based file-fetch mechanism on at least one
  later round -- traced to a lossy console-encoding path in the fetch
  step, not the review tool's own staleness; repaired again and verified
  via direct remote byte inspection (not just a visual re-read) this
  time. 4 more unit tests (117 total); re-verified for real against
  `agent-bridge` with the new sanitized-environment/system-config-path
  fixes active. This slice has now gone through 10 automated review
  rounds, each finding genuine, progressively narrower issues --
  consistent with this effort's own documented review history on its
  prior slice.
- Real smoke test (not just mocked unit tests): built `agent-bridge` (10
  wheels) then `agent-worktrees` (its own wheel + vendored libs) against
  the SAME `--toolchain-venv` -- both manifests recorded the identical
  `lock_id`, confirming the shared-lock-across-a-run mechanism actually
  works, and every wheel's `Generator:` matched the locked
  `setuptools (84.0.0)` exactly. Full `tools/` suite re-run: zero new
  failures (the only failures are the same ~45 pre-existing, environment-
  specific clean-room/WSL-bash/symlink-sandboxing failures this effort's
  prior slice already documented as unrelated).
- **Not yet done** (named in the Phase 2 checklist): wiring this builder
  into the real `promote_release.py` pipeline; the third-party dependency-
  closure resolution/lag-tolerant selection; and the trust/publication
  contract (attestation, GitHub Release channel). **Next:** pick up one of
  those as the next Phase 2 slice.
- An eleventh review round found 6 more issues, closing out the
  deliberately-deferred `packaging`-dependency gap for real this time: (1)
  **HIGH:** the final `uv build --no-build-isolation` call (and, less
  severely, the toolchain version/marker-environment queries) inherited
  the caller's ambient `PYTHONPATH`/`PYTHONHOME` -- the locked venv
  interpreter still honors those variables, so an ambient module could
  shadow the locked `setuptools` even though the manifest claims the
  locked venv was authoritative. Fixed with a single shared
  `sanitize_subprocess_env()` helper, applied to every subprocess that
  invokes a specific interpreter directly (the build itself, both
  toolchain queries, and venv creation/install). (2) **HIGH:** a shared
  `--toolchain-venv`'s reuse check (`venv_python.is_file()`) proved only
  that an interpreter existed, not that it came from the currently
  validated governed index -- a stale venv built under a prior/different
  trust policy would be silently reused and trusted forever. Fixed by
  publishing a provenance marker (`.governed-feed-provenance.json`,
  recording the validated index URL) atomically alongside the venv at
  publish time; reuse now verifies an EXACT match, and quarantines
  (never deletes) any unmarked or mismatched venv aside before rebuilding
  from the currently-validated index, exactly as if it had never existed.
  (3) `--no-config` does not suppress `UV_CONSTRAINT`/`UV_OVERRIDE`
  (main install) or `UV_BUILD_CONSTRAINT` (source-distribution build
  dependencies) -- any could redirect the locked packages to a direct URL
  regardless of `--index-url`; added to the stripped-variable set. (4)
  closed the deliberately-deferred `packaging`-dependency gap named in
  round 10: rather than declaring/bootstrapping it as a real tool-level
  dependency, `packaging` is now itself one of this toolchain's own
  locked packages (`_LOCKED_TOOLCHAIN_PACKAGES` gained a third entry), and
  `_assert_toolchain_satisfies_build_requires`'s actual parsing/comparison
  now runs as a subprocess THROUGH the locked toolchain's own interpreter
  (a new `_BUILD_REQUIRES_CHECK_SCRIPT`) rather than importing `packaging`
  in the calling process at all -- a genuinely clean machine with just
  Python and `uv` installed now has no dependency gap, closed rather than
  pragmatically worked around. (5) the no-governed-feed-configured error
  message named only the user-level `uv.toml`, even though round 10 had
  already added system-level config-path checking -- updated to mention
  both. (6) a stray control character in `ci.yml` (introduced, ironically,
  by this session's own SSH-fetch-and-rewrite of that file while adding
  the round-10 CI step -- the same lossy-fetch issue already identified
  and worked around for this Journal) had silently replaced the intended
  section symbol (`CONTRIBUTING.md § Code Style`) in a code comment;
  repaired and verified via direct codepoint inspection. 7 more unit
  tests (124 total, all passing); real smoke tests re-verified against
  `agent-bridge`/`agent-worktrees`/`agent-vault`: the shared-`--toolchain-
  venv` reuse path now confirms matching provenance before reporting the
  identical `lock_id`, and the default no-`--toolchain-venv` CLI path
  (the round-10 Windows fix) still succeeds end-to-end with `packaging`
  now present in the recorded `build_toolchain.packages`.
- A twelfth review round found 3 more issues, closing the final credential-
  handling and transport-security gaps: (1) **MEDIUM:** the validated index
  URL may legally carry embedded `user:pass@` credentials (uv supports
  this); persisting the raw value into `.governed-feed-provenance.json`,
  and interpolating it into the quarantine-failure diagnostic, violated
  this effort's own "never log credentials" rule. Fixed with a shared
  `_credential_free_index_identity()` helper, stripping userinfo before
  the value is EVER persisted or displayed -- the raw, possibly-
  credentialed URL is still used for the actual authenticated `uv venv`/
  `uv pip install --index-url` calls themselves, just never stored or
  logged. (2) **MEDIUM:** the hostname allowlist accepted a plain
  `http://<trusted-host>/...` URL, and `UV_INSECURE_HOST` (which disables
  uv's TLS verification for a named host) was never stripped -- either
  path let a network attacker impersonate an allowlisted host while the
  resulting toolchain was still recorded as governed. Fixed by requiring
  an HTTPS scheme in `_validated_trusted_index_url` and adding
  `UV_INSECURE_HOST` to the stripped-variable set. (3) the race-losing
  publisher's rename-failure fallback treated ANY existing interpreter at
  the destination as proof a legitimate winner published there, without
  checking its provenance -- two callers validating DIFFERENT indexes
  could both observe an absent destination before either publishes, so
  the loser could silently trust a venv sourced from the other caller's
  different index. Fixed by requiring the same `_provenance_matches` check
  used by the normal reuse path here too. 8 more unit tests (132 total,
  all passing; zero `F`/`E` markers in the pytest dot stream, cross-
  checked against `--collect-only`'s own count); real smoke test
  re-verified against `agent-worktrees` (fresh build) then `agent-bridge`
  (reuse) sharing the same `--toolchain-venv` against the real governed
  feed -- both manifests recorded the identical `lock_id`, and the
  provenance marker now stores the (credential-free, since this feed has
  none embedded) validated index URL.
- A thirteenth review round found 2 more issues, resolving a genuine
  architectural hazard in the quarantine design itself: (1) **HIGH:** the
  quarantine rename (moving a mismatched venv aside before rebuilding)
  could move a shared toolchain out from under another process actively
  building against it right now -- two callers racing on the same shared
  path could each observe the other's provenance as mismatched and rename
  a live, in-use venv aside mid-build. (2) the reuse identity ignored the
  requested `--python`: a venv built for one interpreter could be
  silently returned for a later call that explicitly asked for a
  different one, running markers/builds against the wrong interpreter.
  **Both resolved by removing the quarantine mechanism entirely**, not
  patching around it: `resolve_toolchain_lock` now NEVER renames, deletes,
  or otherwise disturbs an occupied `--toolchain-venv` path. When the
  shared slot's provenance doesn't match this call's own validated index
  AND requested interpreter (now part of the provenance marker), it
  resolves into a deterministic, content-addressed sibling directory
  keyed on that exact (index, python) identity instead -- built fresh
  there if needed, reused there on a repeat call with the same differing
  identity, and never touching the original occupied path. A mismatch
  found AT that identity-keyed alternate path is a genuine anomaly (never
  an expected race) and fails closed rather than silently rebuilding over
  it. Net +2 unit tests (134 total: 2 provenance-mismatch tests rewritten
  for the new never-touch-the-shared-path behavior, 1 obsolete
  quarantine-specific test removed as no-longer-applicable, 3 new --
  repeat-mismatch reuse, anomalous-alternate-mismatch, and python-identity
  mismatch; all passing). Smoke-tested for real again: built
  `agent-worktrees` (fresh) then `agent-bridge` (reuse, same `lock_id`)
  against the live governed feed; then hand-simulated a provenance
  mismatch on the shared venv and confirmed the rebuild landed in a
  correctly-marked alternate sibling directory while the original
  (mismatched) marker at the shared path was left completely untouched.
- A fourteenth review round found 2 more issues: (1) `_credential_free_
  index_identity` only stripped URL userinfo -- a governed feed using a
  SIGNED URL (e.g. a `?token=...` query parameter) would still persist
  that credential to disk despite the "credential-free" contract. Fixed
  by also stripping the query string and fragment before the value is
  ever persisted or displayed, same as userinfo; the raw URL (including
  its original query/fragment) is still used for the actual authenticated
  `uv` calls. (2) every direct `python -c <script>` subprocess invocation
  (the marker-environment query, the toolchain version query, and the
  build-requires check script) was vulnerable to a current-directory
  `sys.path` injection: a local `json.py`/`platform.py` reachable from the
  subprocess's cwd could shadow the stdlib module the script imports and
  forge its result -- stripping `PYTHONPATH`/`PYTHONHOME` does not close
  this vector, since Python historically prepends an empty/cwd entry to
  `sys.path` for `-c` regardless. Fixed by adding `-I` (isolated mode) to
  all three invocations, which excludes the current directory from
  `sys.path`. Net +3 unit tests (137 total, all passing): one new test
  covering query/fragment stripping, two new tests asserting `-I` appears
  in the version-query and marker-environment-query command shapes (the
  build-requires-check script's `-I` usage is already asserted by the
  existing shared `_dispatch_toolchain_subprocess` test helper used across
  many tests). Smoke-tested for real again: built `agent-worktrees` fresh
  against the live governed feed with the isolated-mode queries active --
  identical `lock_id` as prior rounds, confirming no behavioral regression.
- A fifteenth review round found 2 more issues, the first a genuine flaw
  in round 14's own fix: (1) stripping the ENTIRE query string from the
  persisted/compared identity conflates distinct trusted index URLs that
  merely SHARE a host and path -- a query parameter can select a tenant
  or feed (e.g. `?feed=A` vs `?feed=B`), not just carry a credential, so a
  venv installed from one would be silently considered valid for the
  other. Fixed by replacing the stripped-string comparison with a new
  `_opaque_index_identity`: a one-way hash of the FULL, unredacted URL
  (userinfo, query, and fragment all included), persisted/compared
  instead of any human-readable redacted form -- preserves full
  distinguishing power (no two meaningfully different URLs collide)
  while remaining safe to persist or display, since a hash cannot be
  reversed to recover the original secret. `_credential_free_index_
  identity` (the round-12/14 stripped-string helper) is now reserved
  for human-readable DISPLAY only -- it is no longer used for any
  persistence or identity comparison. A side effect: two validated URLs
  differing only by embedded credentials (not query) are now ALSO
  treated as different identities -- a credential rotation routes to a
  fresh alternate slot rather than silently reusing the old one, which is
  the correct, more conservative direction for a fail-closed contract.
  (2) the occupied-shared-slot check tested only `venv_python.is_file()`,
  so an existing but EMPTY or partially-built directory at
  `--toolchain-venv` (e.g. manually pre-created by an operator, or
  residue from a crashed prior run) was not detected as occupied -- the
  code would then attempt to build directly into it, and the eventual
  publish rename would fail (Windows rejects renaming onto an
  already-existing destination, even an empty one), exactly the class of
  bug round 10 fixed for the *default* no-`--toolchain-venv` path but
  missed for an explicit, pre-existing `--toolchain-venv` path. Fixed with
  a new `_occupied_by_other_identity` check: ANY existing directory that
  is not a complete, provenance-matching venv for this exact identity
  (mismatched, stale/unmarked, OR simply empty/partial) is now routed to
  the alternate slot before staging ever begins, not discovered only when
  the publish rename itself fails. 6 more unit tests (140 total, all
  passing: 2 rewritten for the opaque-hash marker schema and the new
  harsher credential-rotation semantics, 1 new covering the query-string
  tenant-selector regression, 1 new covering the hash's one-way,
  non-reversible property, 1 new covering the pre-existing-empty-
  directory routing, plus removal of the no-longer-accurate "different
  credentials still match" assertion). Smoke-tested for real again: built
  `agent-worktrees` fresh against the live governed feed; then built a
  SECOND plugin against a MANUALLY pre-created, empty `--toolchain-venv`
  directory and confirmed the build correctly routed into a fresh
  alternate sibling directory instead of attempting (and failing) an
  in-place rename.
- A sixteenth review round found 3 more issues: (1) the user-/system-level
  uv.toml check never consulted PROJECT-level config (`uv.toml`/
  `pyproject.toml`'s `[tool.uv]`), which uv itself checks FIRST -- a
  project-only governed default was invisible, and a project-level
  override could be silently skipped in favor of a lower-precedence
  user-/system-level URL. Fixed with a new `_project_uv_toml_candidates`
  that walks upward from the current working directory (stopping at the
  first `uv.toml` or `pyproject.toml` found, exactly like `uv` itself),
  checked before user-/system-level config and skipped entirely when
  `UV_CONFIG_FILE` is set (that variable's own exclusivity). (2) the
  provenance marker recorded the `--python` SELECTOR TEXT, not the
  interpreter it actually resolves to -- reusing the same text (e.g.
  `python3`, or a symlink) after `PATH` reordering or a repointed symlink
  would silently match and reuse a venv built for a now-different
  interpreter. Fixed with a new `_resolve_interpreter_identity`: asks `uv`
  itself (`uv python find`, the same resolution `uv venv --python` uses)
  then resolves any symlink in the result, persisting/comparing THAT
  instead of the caller's raw text. (3) the build-requires verifier
  ignored two meaningful parts of a PEP 508 requirement: a direct URL
  reference (`name @ https://...`) has an EMPTY specifier and trivially
  "passed" against any installed version, and an extras clause
  (`name[extra]`) "passed" without the extra's own dependencies ever being
  installed -- both violate the fail-closed contract. Fixed by rejecting
  both outright in `_BUILD_REQUIRES_CHECK_SCRIPT`. 9 more unit tests (149
  total, all passing). The marker schema change required trimming other
  docstrings/comments to stay under the 1,000-line module cap (985 lines).
  Smoke-tested for real again: built `agent-worktrees` fresh against the
  live governed feed, confirming `uv python find` resolution works
  end-to-end and the marker now records the resolved interpreter path.
- A seventeenth review round found 1 more issue: the venv was published
  (provenance marker written, then renamed into place) BEFORE its
  installed versions were actually validated -- the `importlib.metadata`
  query ran only AFTER publish, outside the build branch. If that query
  failed (malformed output, a missing package), the venv was already
  published with a matching marker, so `_occupied_by_other_identity`
  would treat it as complete and every retry would reuse the same broken
  venv and fail again, rather than rebuilding -- the same class of
  poisoning hazard earlier rounds fixed for the old quarantine design,
  reintroduced via this different structural path. Fixed by extracting
  the query into `_query_toolchain_versions` and calling it against the
  STAGING venv BEFORE the marker is written or the rename attempted; a
  failure there now simply discards the (never-published) staging
  directory, exactly like a `uv venv`/`uv pip install` failure already
  did. A lost publish race still re-queries the actual WINNING venv
  rather than trusting the (now-discarded) staging copy. 1 more unit test
  (150 total, all passing). Trimmed several more docstrings/comments to
  stay under the 1,000-line module cap (993 lines -- this module is now
  within ~1% of that cap; any further substantive finding will likely
  require splitting a piece of it into a third module rather than
  trimming comments further). Smoke-tested for real again: built
  `agent-worktrees` fresh against the live governed feed with the
  reordered validate-then-publish sequence active.
- An eighteenth review round found 1 more issue: the project/user/system
  config-discovery loop (`_effective_default_index_url`) would silently
  `continue` past a higher-precedence candidate that EXISTED but failed
  to parse (malformed TOML, or an unreadable file), falling through to a
  lower-precedence candidate instead -- `uv` itself would not silently
  fall through to a different file either, so a malformed project-level
  `uv.toml` could wrongly let a DIFFERENT, lower-precedence (user-level)
  URL win. Fixed by returning `None` (fail closed) as soon as an existing
  candidate fails to parse, rather than continuing the loop -- a
  `pyproject.toml` simply lacking a `[tool.uv]` table remains a normal
  continue (not malformed, just carries no uv config). 1 more unit test
  (151 total, all passing). Trimmed further to stay under the module cap
  (997 lines -- within 0.3% of the cap; any further substantive finding
  will very likely require splitting a piece of this module out rather
  than trimming comments further). Smoke-tested for real again: built
  `agent-worktrees` fresh against the live governed feed.
- `tools/build_toolchain_lock.py` reached 997/1,000 lines with the
  eighteenth round's fix (no further headroom), and a nineteenth round's
  finding needed new code -- split its "what index does this machine
  trust" concern (project/user/system `uv.toml` discovery, the governed-
  feed allowlist gate, and the credential-free/opaque index-identity
  helpers) into a new `tools/governed_feed_trust.py`, re-imported and
  re-exported from `build_toolchain_lock.py` exactly the way
  `build_toolchain_lock.py` itself is re-imported/re-exported from
  `build_python_artifacts.py`. Every existing caller/test kept seeing the
  same names on `build_toolchain_lock.py`; no test changes were needed
  for the split itself. 997 -> 758 lines; new module 297 lines. Verified
  behavior-neutral: full test suite (151 tests) and
  `check-module-size.py` both passed unchanged before any new code was
  added on top.
- A nineteenth review round found 1 more issue, on top of the split: the
  validated index URL was passed directly in `uv pip install`'s own argv
  (`--index-url <url>`), which (a) makes a credentialed URL visible in
  process listings, and (b) silently discarded a NAMED `[[index]]`
  entry's own `name`, since `--no-config --index-url` supplies only an
  anonymous URL -- a `UV_INDEX_<NAME>_USERNAME`/`PASSWORD`-authenticated
  governed feed would lose its authentication entirely. Fixed by
  threading the index's own `name` through `_effective_default_index_url`/
  `_validated_trusted_index_url` (now returning `(url, name)` instead of
  a bare `url`), and replacing the install's `--no-config --index-url`
  with a minimal, sanitized temp `uv.toml`-shaped file (written next to
  the staging venv, cleaned up in the existing `finally:` block, success
  and failure paths alike) naming just that one validated `[[index]]`
  entry (with `name` when known), pointed to via `UV_CONFIG_FILE` --
  `uv`'s own documented exclusivity for that variable already gives the
  same "nothing else can supply a different index" guarantee
  `--no-config --index-url` was providing, without ever putting the
  (possibly credentialed) URL in argv. `UV_INDEX_<NAME>_USERNAME`/
  `PASSWORD`-shaped env vars are deliberately left unstripped so a named
  index keeps authenticating. 2 more unit tests (153 total, all passing):
  a named entry's `name` surviving through both lookup functions, the
  install argv no longer containing the raw URL for both a named and
  unnamed index, the temp config file's content and cleanup (including
  the install-failure path), and a credential env var surviving
  sanitization. `check-module-size.py` still passes (`build_toolchain_
  lock.py` 798 lines, `governed_feed_trust.py` 310 lines -- both with
  real headroom again). Smoke-tested for real again: built
  `agent-worktrees` fresh against the live governed feed, then
  `agent-bridge` reusing the same `--toolchain-venv` -- identical
  `lock_id` on reuse, confirming the `UV_CONFIG_FILE`-based install
  still resolves the exact same governed index as before, and no temp
  config file was left behind in either the venv or the working tree.
- A twentieth review round found 5 more issues. (1) `UV_NO_CONFIG` was
  left ambient -- `uv` treats it as an equivalent of `--no-config`, so it
  ignores round 19's own `UV_CONFIG_FILE` and falls back to its implicit,
  ungoverned default index; added to the install call's stripped-variable
  set. (2) the sanitized temp index-config file could carry the raw
  validated URL (including embedded credentials) at the process umask's
  default, broader permissions -- `Path.write_text()` creates then writes
  as two separate steps, leaving a window at non-restrictive permissions;
  fixed with a single atomic `os.open(..., 0o600)` + `os.fdopen()` so
  restrictive owner-only permissions apply from the moment the file
  exists. (3) a rename failure caused by a DIFFERENT identity winning the
  publish race (between this call's own occupancy check and its own
  publish attempt) was treated as a hard failure instead of what it
  actually is: a normal race this call's own already-validated staging
  venv can resolve by publishing to its OWN deterministic alternate slot
  instead -- fixed with a new `_publish_staging_venv` helper that
  redirects exactly once (a SECOND mismatch, found at the alternate slot
  itself, remains a genuine anomaly and still fails closed). (4) the
  opaque index-identity hash (`_opaque_index_identity`, since round 5)
  was a BARE `sha256(url)` -- most of a governed-feed URL is predictable,
  so the persisted digest was an offline-crackable verifier for a
  low-entropy embedded password/token even though it could not be
  reversed. Fixed with a new per-machine keyed digest (`hmac` keyed by
  `_provenance_key()`, a random 32-byte key generated once and persisted
  with restrictive permissions under the same per-user state directory
  convention as `tools/_admission_protocol.py`'s own `admission_dir()`)
  -- an attacker without that key file can no longer test credential
  guesses against the persisted digest at all. (5) the new test suite's
  always-on CI step was not path-gated, violating `TESTING.md`'s own
  "gate specialized suites by changed paths" invariant; fixed by adding a
  `git diff --name-only`-based detection step (mirroring this workflow's
  own existing `installation-context` pattern) that gates the step on
  changes to the builder/toolchain-lock/trust modules and their test
  file.

  3 more unit tests (156 total, all passing): a race against a different
  identity redirecting to the alternate slot (replacing the old test that
  asserted the now-superseded fail-closed behavior for that exact
  scenario), a second mismatch AT the alternate slot still failing
  closed, the keyed digest differing by key and never equaling the bare
  hash, and the per-machine key persisting/reusing across calls with
  restrictive permissions (POSIX). An autouse fixture now isolates every
  test in the file from this machine's own real, persisted key material.
  `check-module-size.py` still passes (`build_toolchain_lock.py` 870
  lines, `governed_feed_trust.py` 370 lines). Smoke-tested for real
  again: built `agent-vault` fresh against the live governed feed WITH
  `UV_NO_CONFIG=1` set ambiently in the environment, confirming the
  governed index is still used (not silently bypassed) and no temp
  config file or stray artifact was left behind; confirmed the
  per-machine provenance key file is created under the expected per-user
  state directory.
- A twenty-first review round found 5 more issues plus 2 "previously
  missed" findings in unchanged code. (1) the build BACKEND (which
  executes arbitrary code from the source tree) still saw an ambient
  credentialed index URL or named-index credential env var during the
  final `uv build --no-build-isolation` call, even though that build
  needs no index access at all; fixed by stripping the same package-
  source variables (plus credentials this time) from that subprocess's
  own env in `build_python_artifacts.py`. (2) `0o600` mode bits do not
  establish an owner-only ACL on Windows -- the sanitized index-config
  file could still inherit a broader ACL from its caller-selected parent
  directory; fixed with a new `_restrict_file_to_owner` (strips inherited
  permissions and grants Full Control to only the current user + SYSTEM
  via `icacls`, applied to the file while still EMPTY, before its secret-
  bearing content is written). (3) `_provenance_key`'s `O_CREAT|O_EXCL`
  open made the key file visible (0 bytes) to a concurrent reader before
  the 32 key bytes were written, and a crash in that window left a
  permanently-malformed file every later call kept reading back; fixed
  by writing to a uniquely-named temp file first, then publishing via
  `os.replace` so only a fully-written 32-byte file is ever visible at
  the final path. (4) "previously missed": `_resolve_interpreter_identity`
  probed `uv python find` with the CALLER's own ambient config while
  `uv venv` itself was created with `--no-config`, so the two could
  silently resolve different interpreters; fixed by computing the
  sanitized, `--no-config` environment ONCE (before identity resolution)
  and reusing it for both. (5) "previously missed": a failed probe fell
  back to the caller's raw selector text instead of failing closed --
  exactly the false-match hazard this function exists to prevent (two
  calls whose probe fails for genuinely different actual interpreters,
  but share the same selector text, would silently compare equal); fixed
  to raise instead. The shared package-source-variable strip list and
  credential-variable pattern were ALSO factored out of both
  `build_toolchain_lock.py` and `build_python_artifacts.py` into a new
  `governed_feed_trust.strip_package_source_env_vars` (an opportunistic
  dedup that also recovered headroom `build_python_artifacts.py` needed
  after fix (1) pushed it over the module cap).

  9 more unit tests (165 total, all passing). `check-module-size.py`
  still passes (`build_toolchain_lock.py` 934 lines, `governed_feed_
  trust.py` 409 lines, `build_python_artifacts.py` 995 lines -- the
  latter two now razor-thin on headroom; a further substantive finding
  touching either will very likely require another split). Smoke-tested
  for real again: built `agent-worktrees` fresh then `agent-bridge`
  reusing the same `--toolchain-venv` against the live governed feed --
  identical `lock_id`, confirming the reworked interpreter-identity
  resolution still reuses correctly; confirmed via `Get-Acl` that no
  stray `*.index-config.toml` file was left behind and the provenance
  marker/key files carry the expected owner-restricted ACLs on this
  Windows machine.
- A twenty-second review round found 3 more issues. (1) the HMAC
  provenance key itself was just as credential-bearing as the index-
  config file it protects, but was never hardened via
  `_restrict_file_to_owner` -- fixed by applying it there too, which
  required moving `_restrict_file_to_owner` (and `ArtifactBuildError`,
  which it raises) down into `governed_feed_trust.py` -- the lowest
  layer both the key file (defined there) and the index-config file
  (`build_toolchain_lock.py`, which now imports/re-exports both) need
  it from. (2) empirically, `icacls <path> /inheritance:r /grant:r
  <owner>:F SYSTEM:F` does NOT remove already-inherited ACEs on this
  repo's own machines as the Microsoft documentation for `/inheritance:
  r` implies -- it converts them to explicit entries instead, so
  Authenticated Users/BUILTIN\Users/BUILTIN\Administrators all survived
  the original fix. Fixed by explicitly stripping those well-known,
  locale-independent SIDs afterward, then VERIFYING the final `icacls`
  query output names only the owner and SYSTEM before trusting the file
  as hardened -- a credential file whose ACL cannot be confirmed
  restrictive must never be silently trusted as protected. (3) two
  concurrent first-run callers could both observe a missing provenance
  key and each publish their own via `os.replace`; whichever landed LAST
  silently became the real machine key while the other caller kept
  trusting its own (no-longer-persisted) in-memory bytes, making its own
  provenance computations disagree with every other caller. Fixed by
  re-reading and returning the file's ACTUAL final content after
  publishing, rather than the in-memory key a call itself generated.
  Also fixed the CI path-gate step (round 20) to include
  `tools/uv_editable_ref.py`, which `build_python_artifacts.py` imports
  but the gate's changed-path expression had omitted.

  8 more unit tests (167 total, all passing). Tests that exercise
  `_opaque_index_identity`/`_provenance_key` without otherwise mocking
  subprocess calls now get a file-level autouse default stub for
  `subprocess.run` (this machine's own real `icacls` behaves unreliably
  against paths inside pytest's own tmp tree, the same untrusted-mount-
  point quirk this file's own pytest-teardown workarounds already
  document elsewhere -- unrelated to this fix's actual correctness,
  separately verified via real smoke tests against normal paths).
  `check-module-size.py` still passes (`build_toolchain_lock.py` 883
  lines, `governed_feed_trust.py` 542 lines). Smoke-tested for real
  again with a freshly-generated key: `Get-Acl`/`icacls` now confirm
  only `NT AUTHORITY\SYSTEM` and the owning user have access to the
  provenance key file, with no `BUILTIN\Administrators`/`Authenticated
  Users`/`Users` entries surviving.
- A twenty-third review round found 1 more new issue, plus re-flagged
  round 22's key-publish-race fix as still insufficient. (1) the final
  ACL verification used SUBSTRING matching, so an inherited explicit ACE
  like `DOMAIN\svc-backup` was wrongly accepted when the real owner was
  `DOMAIN\svc` (a substring of it), and any principal merely containing
  the word "system" was accepted as `NT AUTHORITY\SYSTEM` -- silently
  certifying a credential-bearing file as owner-only while another
  principal could still read it. Fixed by parsing the EXACT principal
  name from each `icacls` ACE line (everything before `:(`) and
  comparing it, normalized, against the owner and the literal
  `"nt authority\system"` -- never a substring check. (2) round 22's
  "re-read the final persisted value" fix for the key-publish race was
  judged insufficient: two callers could still each generate and publish
  a genuinely DIFFERENT key, with whichever `os.replace` landed last
  silently becoming the real one -- the other caller had already
  returned (and could already be persisting provenance keyed on) a value
  no longer on disk by the time it would have re-read. Replaced with a
  real lockfile (`<key-path>.lock`, `O_CREAT | O_EXCL`) that serializes
  first-run creation: a caller re-checks for an existing key AFTER
  acquiring the lock (another caller may have published while this one
  waited), so AT MOST ONE caller per machine ever actually creates the
  key -- every other caller, racing or not, reads back that exact same
  one. Bounded by a generous, now test-overridable timeout so a crashed
  lock-holder cannot wedge every future caller forever.

  4 more unit tests (170 total, all passing): two tests proving the
  substring-match ACL-verification bug is closed (a similarly-named
  principal, and a principal merely containing the word "system"), a
  REAL-THREAD test with 4 concurrent callers converging on one identical
  key via the actual lockfile (not a mocked race), and a bounded-timeout
  test for a crashed/abandoned lock. `check-module-size.py` still passes
  (`governed_feed_trust.py` 591 lines). Smoke-tested for real again with
  a freshly-generated key: `icacls` still confirms only `NT
  AUTHORITY\SYSTEM` and the owning user have access.
- `tools/build_toolchain_lock.py` hit 997/1,000 lines with no headroom.
  Split its "what index does this machine trust" concern (project/user/
  system `uv.toml`/`pyproject.toml` discovery, the trust-policy
  allowlist check) into a new `tools/governed_feed_trust.py`, re-
  imported/re-exported from `build_toolchain_lock.py` exactly like that
  module is re-imported from `build_python_artifacts.py` -- a component
  boundary, not a reusability concern. Verified behavior-neutral (151
  tests) before adding anything new.
- A twenty-fourth review round found 1 new issue plus 3 previously
  missed. (1) `_restrict_file_to_owner`'s owner resolution used the
  `USERDOMAIN`/`USERNAME` environment variables -- ordinary, caller-
  controlled process environment, not an authenticated property of the
  process token; a modified environment could make the hardening grant/
  verify against a forged principal. Fixed with a new
  `_current_token_identity` helper resolving the REAL current process
  token's account name and SID via `whoami /user /fo csv /nh`, never
  `os.environ`; `icacls` now grants by the resolved SID, and the final
  verification compares `icacls`'s own resolved display name, sourced
  from that same OS-backed identity. (2) `_project_uv_toml_candidates`
  stopped its upward walk at ANY `pyproject.toml`, even one with no
  `[tool.uv]` table -- `uv` itself ignores such a file and keeps
  searching parents, so a child/leaf package's own plain
  `pyproject.toml` could shadow a real parent project's index. Fixed
  with a `_pyproject_declares_tool_uv` peek before stopping the walk.
  (3) the POSIX system-level config tier checked `/etc/uv/uv.toml`
  before `/etc/xdg/uv/uv.toml` unconditionally, never consulting
  `XDG_CONFIG_DIRS` at all -- now honors `XDG_CONFIG_DIRS` (colon-
  separated, in listed order; defaulting to `/etc/xdg` when unset/empty)
  before falling back to `/etc/uv/uv.toml`, matching uv's own
  `locate_system_config_xdg`/`system_config_file`. (4) two stale
  comments still referenced the removed round-13 quarantine design --
  reworded to state only the current invariant.

  11 more unit tests (181 total, all passing). `check-module-size.py`
  passes (`governed_feed_trust.py` 688 lines, `build_toolchain_lock.py`
  883 lines, `build_python_artifacts.py` 995 lines -- razor-thin, ~5
  lines of headroom). Smoke-tested for real again against the live
  governed feed, confirming via `Get-Acl`/`icacls` that the provenance
  key and index-config files carry genuinely owner-only ACLs.
- A twenty-fifth review round found 5 more genuine issues, plus
  confirmed 3 stale review threads already resolved (round 20's HMAC
  keying; the pre-existing CI gating for this test module) rather than
  re-fixing them. (1) a TOCTOU race: the occupied-by-other-identity
  check ran BEFORE interpreter-identity resolution (itself a real `uv
  python find` subprocess), leaving a window where a concurrent,
  different-identity publisher could populate `venv_dir` during that gap
  and get silently reused. Extracted into `_target_dir_for_identity`,
  now called as the LAST thing before the reuse/build decision. (2) the
  credential-bearing index-config temp file was a SIBLING of the
  staging venv directory in the caller-selected (possibly multi-
  principal-writable) `target_dir.parent`, reopened by pathname after
  hardening -- another local principal there could rename/replace/
  symlink its path before `uv` opened it via `UV_CONFIG_FILE`. Fixed by
  hardening the STAGING DIRECTORY itself right after creation and moving
  the config file inside it (removed explicitly before the directory is
  renamed to publish, or it would be published right along with it).
  (3) `whoami`/`icacls` were invoked by bare name -- resolved through the
  current directory/`PATH`, where a substituted executable could forge
  the identity or no-op the hardening. Both now resolve
  `%SystemRoot%\System32\<tool>.exe` via a new `_trusted_system32_tool`
  helper, failing closed if missing. (4) `_pyproject_declares_tool_uv`
  treated a malformed/unreadable `pyproject.toml` the same as one with
  no `[tool.uv]` table, silently certifying a DIFFERENT parent project's
  index -- `uv` itself errors on a malformed one instead; now
  distinguishes the two and fails closed. (5) 4 re-exported-only names
  tripped this repo's required `ruff check --select F,E9` (F401) --
  marked with `# noqa: F401`. Fixing (5) revealed this test module's own
  CI step had never actually been REACHED in 24+ prior rounds (the
  `guards + lint` job always failed earlier at this same lint step
  first); running it for the first time caught one further, pre-
  existing, genuinely cross-platform test bug (a Windows-literal-path
  assertion that never matched on Linux CI) -- fixed alongside. Live
  smoke testing (not the automated review) then surfaced two more real
  bugs in the new directory-level hardening itself: `OWNER RIGHTS` (a
  dynamic per-object principal directories inherit by default) needed
  adding to the broad-principal strip list, and combining
  `/inheritance:r` + `/grant:r` in one `icacls` call does not reliably
  produce an inheritable ACE for the granted principal on a directory --
  fixed by adding explicit `(OI)(CI)` inheritance flags to the grant.

  10 more unit tests (191 total, all passing). `check-module-size.py`
  and `ruff check --select F,E9` both pass. Smoke-tested for real again
  against the live governed feed: `resolve_toolchain_lock` succeeds, the
  index-config file leaves no leftovers anywhere, and the published
  venv's own ACL is hardened to only the resolved identity and `NT
  AUTHORITY\SYSTEM`.
- A twenty-seventh review round found 4 more issues (all 4 of round
  26's confirmed resolved). (1) `_trusted_system32_tool` resolved the
  system directory from `%SystemRoot%` -- itself caller-controlled
  process environment an attacker could repoint at a directory with
  substituted `whoami.exe`/`icacls.exe`, recreating the exact bypass
  this helper exists to close. Replaced with `_system_directory`,
  calling the `GetSystemDirectoryW` OS API directly. (2) the ACL
  verifier hardcoded the English display name `"NT AUTHORITY\SYSTEM"`,
  and the grant used the literal name `"SYSTEM"` -- both localized on a
  non-English Windows installation. Now grants by the well-known
  `S-1-5-18` SID directly and resolves ITS OS-reported display name via
  `_well_known_sid_display_name` (`LookupAccountSidW`/
  `ConvertStringSidToSidW`). (3) a crashed lock holder left
  `_provenance_key`'s own `O_EXCL` lockfile on disk forever -- every
  call after the original timeout would wait out the same timeout and
  fail closed, permanently. Added a PID-recording, liveness-checking
  stale-lock reclaim path. (4) reworded 7 comments narrating this
  effort's own prior review rounds/revisions instead of stating only the
  current invariant.

  5 more unit tests (200 total, all passing). Smoke-tested for real
  again against the live governed feed.
- A twenty-eighth review round found the round-27 stale-lock fix (3,
  above) was itself NOT atomic: two waiters could both observe the same
  dead PID, both unlink the stale lock, and the second could then also
  unlink the first's brand-new, genuinely live replacement purely by
  pathname -- a real two-thread reproduction against that design
  converged on two DIFFERENT published keys instead of one. Replaced the
  entire manual lockfile-plus-liveness-check scheme with a real OS-
  backed, genuinely exclusive lock (`_provenance_key_lock`: a named
  Windows mutex via `CreateMutexW`, or a POSIX `flock` advisory lock) --
  the OS itself owns exclusivity and releases it automatically the
  instant the holding process exits for ANY reason, including a crash,
  so there is no separate "is the old holder still alive" question to
  answer or race to get wrong; `_process_is_alive` and the PID-recording
  scheme were removed entirely as no longer needed. Also added a
  dedicated, path-gated `windows-python-artifact-builder` CI job
  (`.github/workflows/ci.yml`) running just the 3 genuinely Windows-OS-
  API-only tests at the time (selected via a new `windows_only` pytest
  marker; a 4th, the round-30 `LockFileEx` contention test, was added
  later -- see below) that the Ubuntu `guards + lint` job's own tests
  skip themselves out of -- those production paths had never actually
  executed in required CI at all before this. Reworded the remaining
  review-round labels (round 19 through round 27) throughout
  `tools/test_build_python_artifacts.py`'s
  own comments to timeless technical descriptions, keeping this Journal
  as the sole place that retains the historical round-by-round mapping.

  2 fewer, net, unit tests (198 total, all passing): removed
  `_process_is_alive`'s own 2 dedicated tests and the now-invalid
  stale-lock-reclaim test (replaced by a stale-lock-file-does-not-block
  regression and a genuinely-held-lock-times-out test, using a real
  background thread rather than a faked lockfile). `check-module-size.py`
  and `ruff check --select F,E9 --output-format=github .` both pass
  clean. Smoke-tested for real again against the live governed feed,
  including directly exercising the real OS mutex/flock acquisition.
- Round 28's push broke the required `guards + lint` Ubuntu job again:
  the new `windows_only`-marker split revealed that tests forcing
  `sys.platform == "win32"` to exercise Windows-shaped code on the real
  Linux runner now hit genuine `ctypes.windll.*` calls, and
  `ctypes.windll` does not exist as an attribute at all on non-Windows
  platforms (unlike `fcntl`, a cleanly-absent importable module). Fixed
  by branching `_provenance_key_lock` on `hasattr(ctypes, "windll")`
  (actual capability) instead of `sys.platform` (spoofable), and by
  mocking `_well_known_sid_display_name` directly at the handful of test
  sites that restore the real `_verify_restricted_acl` but run on Linux.
  198/198 tests pass; `guards + lint` finally went green END-TO-END for
  the first time in the PR's history (~12.5 min run, every step
  including the late `ruff` step actually reached and passed).
- A twenty-ninth review round (generated against the round-28 commit,
  predating the ctypes.windll fix above) found one more genuine issue:
  the named Windows mutex (`Local\...`) used by `_provenance_key_lock`
  is scoped to ONE Terminal Services session, so two processes for the
  same account in different sessions would each wait on a DIFFERENT
  mutex object, reopening the exact race this lock exists to close.
  Replaced the named mutex with a `LockFileEx` byte-range lock on the
  lock file itself -- visible host-wide regardless of session, with no
  separate kernel-namespace ACL to get right, and still released
  automatically by the OS the instant the holding handle closes for any
  reason. The round's other finding (a stale "Round 25 moved..." test
  comment) was already resolved by the ctypes.windll-fix commit above,
  which this review predates. 198/198 tests pass, ruff/module-size
  checks clean, and smoke-tested genuine cross-PROCESS exclusion
  directly: a parent process holds the lock, a real child process
  blocks until the parent releases, then acquires immediately.
- A thirtieth review round found two issues in the required
  `windows-python-artifact-builder` job itself. (1) It used a bare
  `pip install pytest` instead of `uv`, violating this repo's own
  dependency-tooling rule; replaced with `astral-sh/setup-uv` +
  `uv run --with pytest`, matching this file's other Windows jobs. (2)
  More substantively, that job did not actually gate the round-29
  `LockFileEx` fix at all: its only `windows_only` tests covered
  System32/SID lookup, while the lock's own concurrency tests are
  unmarked, same-process, cross-THREAD tests -- they only ever ran in
  the Ubuntu job (exercising the `fcntl` branch, never `LockFileEx`) and
  couldn't have exercised the cross-session gap even running on
  Windows, since two threads in one process share a session by
  definition. Added a new `windows_only` test spawning a genuine CHILD
  PROCESS to hold/contend for the lock, proving real OS-level
  `LockFileEx` exclusion end-to-end, and wired it into the required
  lane.

  1 more unit test (199 total, all passing; 3 still skipped on Ubuntu,
  as before -- the new test runs for real on Windows).
  `check-module-size.py` and `ruff check --select F,E9
  --output-format=github .` both pass clean. The exact `-m windows_only`
  pytest invocation (matching what `uv run --with pytest` ultimately
  executes) passes all 4 Windows-only tests on a real Windows machine;
  the `uv run` wrapper itself couldn't be locally verified due to an
  unrelated broken `uv` shim on this dev machine, so real CI is the
  authoritative check for that one step.
- A thirty-first review round found two issues. (1) A stale journal
  count (still said "3" Windows-only tests above, after round 30 added
  the `LockFileEx` contention test as a 4th) -- corrected. (2) More
  substantively, a genuine bug that an earlier round's fix had left
  half-done: `resolve_toolchain_lock` resolved `python_identity` via
  `_resolve_interpreter_identity`/`uv python find` for its PROVENANCE
  MARKER, but then created the venv with the caller's raw `python`
  selector text in a SEPARATE `uv` invocation -- if PATH was reordered
  or a selector symlink was repointed between the two calls, `uv venv`
  could create the environment under a DIFFERENT interpreter than the
  one just probed, while the marker still recorded the earlier-resolved
  identity, letting a later caller reuse a mismatched venv under false
  provenance. Fixed by always passing the already-resolved, absolute
  `python_identity` to `uv venv --python`, never the raw selector text
  (kept at the same `--no-config <dir> --python <value>` positional
  shape so the ~25 existing tests asserting the staging directory stays
  at a fixed argv position needed no restructuring, only the VALUE
  changed).

  199 tests total (unchanged -- no test added/removed this round, only
  a real bug fixed and existing assertions re-validated against the new
  value), all passing. `check-module-size.py` and `ruff check --select
  F,E9 --output-format=github .` both pass clean. Smoke-tested for real
  against the live governed feed: confirmed the actual `uv venv`
  subprocess invocation receives the fully-resolved absolute
  interpreter path via `--python`, not a bare selector, and that the
  resulting toolchain lock resolves correctly end-to-end.

### 2026-10-02 - Phase 2 slice 1: `tools/build_python_artifacts.py` (wheel + manifest build)

- Implemented the first real Phase 2 slice: a tool that builds a plugin's
  own wheel plus every vendored `libs/<lib>` wheel it needs (via `uv build
  --wheel`), enumerating the vendored set by reusing
  `uv_editable_ref.find_uv_editable_refs` recursively (the same primitive
  `materialize_main.py` already uses, so artifact coverage and the
  materialized tree can never disagree about which libs are in scope), and
  validating each discovered reference with `uv_editable_problems` -- the
  same acceptance check materialization itself applies -- so this tool can
  never build or describe a source materialization would have refused.
- Manifest fields: `payload_hash` (a working-tree content hash of the
  plugin dir + every vendored lib dir, order-independent -- deliberately
  NOT `git HEAD`, since promotion builds from a scratch tree already
  mutated by version bumps/materialization before the build runs), each
  wheel's `python_tag`/`abi_tag`/`platform_tag` (parsed from the wheel
  filename itself -- the canonical, self-describing source, never guessed
  from the running interpreter, with a hard failure on a genuinely
  conflicting tag across the wheel set), each wheel's sha256, and the
  build `Generator:` actually read from each wheel's own `dist-info/WHEEL`
  (required -- an unreadable/missing one fails the build). All of it,
  including every wheel's own digest, folds into one `artifact_id`.
- Automated PR review (`ThomasMichon/copilot-extensions#4961`) found 8 real
  issues in the first draft, all fixed before merge: vendored-reference
  discovery accepted what materialization would reject (fixed by reusing
  `uv_editable_problems`); the payload hash used `git HEAD` instead of the
  actual working tree the build reads (fixed with a direct content hash);
  the wheel-filename parser mis-parsed an optional PEP 427 build tag
  (rewritten as right-to-left tokenizing instead of a single backtracking
  regex); conflicting platform/ABI tags across a wheel set were silently
  resolved by whichever wheel came first (now a hard failure); a missing
  `Generator:` was silently recorded as unknown (now a hard failure); the
  `artifact_id` omitted the wheels' own digests (now included); and two
  documentation-process findings (keep the Phase 2 plan item open until
  pipeline-wired; add the required Documentation impact statement).
- 33 unit tests (`tools/test_build_python_artifacts.py`), all green;
  confirmed zero regressions against the rest of `tools/`'s suite (the only
  failures in a full `pytest tools/` run are 45 pre-existing,
  environment-specific `clean-room`/WSL-bash failures unrelated to this
  change). Smoke-tested for real against `agent-bridge` repeatedly across
  every review round: built all 10 wheels (the plugin + its 9 vendored
  libs), every one reporting `setuptools (84.0.0)` as its actual generator,
  manifest written correctly.
- A second review round found 2 more issues (1 real, 1 stale): `build_wheel`'s
  new-wheel detection diffed `out_dir`'s own filenames before/after, which
  would silently see "0 new wheels" on a second invocation rebuilding the
  exact same filename (an identical version rebuilt again, or a retry
  after a later manifest step left a same-named wheel behind) -- fixed by
  building into a fresh temporary staging directory every time and moving
  the single result into `out_dir` (overwriting deliberately), with a new
  regression test and a direct double-invocation smoke test against
  `agent-bridge` confirming it. The "add a Documentation impact statement"
  finding was already addressed in the PR description by the time of this
  round -- the review tooling diffs file content, not the PR body, so it
  could not see that fix; left as a reviewer-visible non-issue rather than
  a code change.
- A third review round found 3 more issues: the payload-hash serialization
  joined `"path:digest"` strings with a plain separator, which is
  ambiguous for pathological filenames (two different `(path, digest)` sets
  can serialize identically) -- fixed with a shared `_hash_fields` helper
  that length-prefixes every field before hashing, applied consistently to
  `directory_content_hash`, `compute_payload_hash`, and `artifact_id`
  itself (which also now folds in every wheel's filename+digest the same
  unambiguous way); `payload_hash` was computed AFTER every wheel had
  already been built, so a build backend leaving residue inside the source
  tree (e.g. setuptools' `build_meta` creating a `*.egg-info` directory
  alongside the sources) would be folded into the identity of the very
  input that produced it -- fixed by computing it before the first build,
  with a regression test simulating exactly that residue; and
  `read_wheel_generator` decoded `dist-info/WHEEL` with `errors="replace"`,
  which would silently accept corrupt metadata as a known toolchain --
  fixed to fail closed on invalid UTF-8. The stale "Documentation impact"
  finding and a stale test-count note recurred across rounds for the same
  PR-body-vs-file-diff reason noted above; both are now also reflected in
  this Journal entry's own diff.
  **Documentation impact:** this effort doc is the sole documentation
  surface for `tools/build_python_artifacts.py` (a new, standalone tool);
  no other repository documentation describes it, and `TESTING.md` does
  not enumerate individual `tools/test_*.py` files, so it remains accurate
  without changes.
- A fourth review round found 1 more real issue and reiterated 1 carried-
  over, non-blocking one: `*.egg-info`'s directory name varies per package
  (unlike the fixed names already ignored), so a build's residue left
  behind from one invocation was still being hashed as part of the NEXT
  invocation's "pre-build" tree -- fixed by ignoring any directory
  component ending in `.egg-info` (mirroring `uv_editable_ref._file_hashes`'s
  own identical exclusion), with a repeated-invocation regression test.
  The carried-over "validate wheel tags semantically, not by string
  equality" finding is real but out of proportion to this slice: resolving
  it needs genuine PEP 425/600 compatibility-class logic (`abi3` forward
  compatibility, manylinux platform-tag hierarchies), and no plugin/lib in
  this repo ships anything but a pure-Python wheel today. Recorded as a
  new, named Open Design Question above rather than solved speculatively,
  matching this effort's own established pattern for genuinely deferred
  work.
- A fifth review round found the most substantial gap yet, confirmed by a
  direct smoke test against `agent-worktrees` (not just `agent-bridge`):
  discovery only ever looked for the dev-branch LIVE, escaping,
  `editable = true` canonical-reference form -- so it found nothing at all
  for a plugin that vendors libs in-tree by design, AND would find nothing
  for ANY plugin once promotion's own `materialize_main.py` has rewritten
  every live reference into exactly that in-tree form (the actual state
  this tool runs against during real promotion). Fixed by classifying each
  `[tool.uv.sources]` entry by its `editable` marker rather than by whether
  it escapes the immediate consumer's own directory: an `editable = true`
  entry is the dev-branch live form (`find_uv_editable_refs`, validated
  against the real top-level plugin only); anything else whose path
  resolves into a `libs/<lib>` directory is an in-tree vendored copy
  (`find_in_tree_lib_sources`, validated with lighter, direction-neutral
  structural checks). The smoke test against `agent-worktrees` additionally
  surfaced a THIRD real shape neither form alone covered: a vendored lib
  cross-referencing a SIBLING vendored lib one level up without
  `editable = true` (`plugins/agent-worktrees/libs/plugin-activation`
  depending on `../dropin-registry`) -- resolved by applying
  `uv_editable_problems`'s strict escaping-form validation ONLY to the
  originally requested top-level plugin, never while recursing into an
  already-discovered vendored lib's own manifest, where a sibling in-tree
  cross-reference is legitimate. Two more real, lower-severity findings
  from this round fixed in the same pass: an out-of-tree `--out-dir` nested
  inside a hashed source directory would fold a prior run's own output
  into the NEXT run's payload hash (now rejected explicitly before
  building); and the manifest's `version` field used the wheel's PEP
  440-normalized spelling (`"0.4.1.dev3"`) instead of the raw declared one
  (`"0.4.1-dev3"`), which would never exactly match the `<plugin>-v<version>`
  release-tag identity this effort documents (now reads the raw version
  from `pyproject.toml` directly, with a sanity check that it still
  corresponds to the wheel's own normalized version). 49 unit tests now
  (`tools/test_build_python_artifacts.py`), including one derived directly
  from the real `agent-worktrees` cross-reference bug the smoke test found;
  re-verified `agent-bridge` and `agent-worktrees` both build correctly.
- A sixth review round confirmed the recursive-discovery fix and found 3
  more real issues against it: the in-tree lib validation only checked the
  lib directory itself for a symlink, missing one nested anywhere below it
  (fixed by reusing `uv_editable_ref._find_symlink`'s own recursive check,
  applied to both vendored libs and -- a second occurrence of the same
  gap -- the top-level plugin directory itself, which had no symlink
  protection at all); the in-tree discovery's `candidate.parent.name ==
  "libs"` check was too permissive, accepting a non-editable path that
  escaped to an UNRELATED plugin's `libs/` directory (fixed by constraining
  accepted locations to the consumer's own `libs/` or, when the consumer
  itself already lives directly under a directory named `libs`, that same
  parent `libs/` folder -- matching `materialize_nested_uv_editable_refs`'s
  own identical "expected sibling location" constraint); and the manifest
  only recorded the artifact SET's aggregate tags, not each wheel's own
  parsed `python_tag`/`abi_tag`/`platform_tag` as the effort's own
  documentation already claimed (fixed by adding them to every wheel
  entry). 52 unit tests now, 3 environment-conditional (skip when this
  particular sandboxed machine's own symlink-resolution restriction makes
  the scenario unexercisable, same limitation already noted for `uv`
  itself elsewhere in this effort's Journal); re-verified both plugins
  build correctly, with their manifests' wheel entries now carrying tags.
- A seventh review round found 3 more real issues: the per-entry symlink/
  structure/location validation applied only to the top-level plugin's
  escaping references (via `uv_editable_problems`, run once) -- a NESTED
  lib's own escaping, `editable = true` reference was queued and built
  completely unvalidated, since recursion deliberately stopped re-running
  the whole-consumer `uv_editable_problems` check (to allow the legitimate
  sibling cross-reference case from the prior round). Fixed by extracting
  a new, single-entry validator (`_validate_editable_canonical_ref`,
  reusing the exact same primitives `uv_editable_problems` itself calls)
  and applying it to every escaping `editable = true` entry at EVERY
  recursion depth, not only the top level; `plugin` (the CLI argument)
  was used directly as a path component (`PLUGINS_DIR / plugin` and the
  manifest filename) with no validation at all, letting an absolute value
  or a `../` traversal escape both -- fixed by reusing `is_safe_lib_name`
  on it the same way a vendored-lib name already is; and two different
  sources producing the identical wheel filename within ONE invocation
  would silently overwrite each other, leaving an earlier manifest entry's
  sha256 describing bytes no longer on disk -- fixed by tracking filenames
  already produced THIS invocation and failing closed on a real collision,
  while still preserving the intentional retry-overwrite behavior for a
  prior invocation's own leftover wheel. 56 unit tests now; re-verified
  both `agent-bridge` and `agent-worktrees` build correctly.
- An eighth review round reported 0 new open findings (its lighter "needs
  a closer look" banner, versus the prior seven rounds' "changes
  recommended") and confirmed both of round seven's HIGH findings
  resolved, but surfaced 3 more real, narrower edge cases from
  code already in place: an `editable = true` entry whose path does NOT
  escape its own consumer root fell through BOTH discovery functions
  entirely (neither `find_uv_editable_refs`, which only returns escaping
  entries, nor `find_in_tree_lib_sources`, which skips every
  `editable = true` entry) and would have been silently omitted from the
  manifest rather than built or explicitly rejected -- fixed with an
  explicit check that fails closed on this unsupported combination;
  deduplicating a vendored lib solely by its final directory name could
  silently drop one of two genuinely distinct sources sharing a name
  (e.g. two different `libs/.../libs/widget` trees) -- fixed by comparing
  the resolved canonical directory whenever a name repeats, failing closed
  on a real mismatch; and a malformed wheel with more than one
  `dist-info/WHEEL` entry would silently trust whichever ZIP member came
  first -- fixed to require exactly one. 59 unit tests now; re-verified
  both plugins build correctly.
- A ninth review round found the previous round's own first fix was
  itself incomplete: a non-editable escaping reference was assumed to
  always be a legitimate sibling in-tree cross-reference that
  `find_in_tree_lib_sources`'s own (deliberately tighter) scan would
  "always" pick up -- but if the target escapes to somewhere outside
  every allowed `libs/` location, that scan also skips it, so the
  `continue` silently dropped the dependency from the artifact set
  entirely (the build still "succeeded"), even though
  `materialize_nested_uv_editable_refs` would refuse the exact same
  reference. Fixed by cross-checking: every non-editable escaping
  reference must appear in that same consumer's own in-tree-discovered
  set, or the build now fails closed naming the exact unaccounted-for
  reference. 60 unit tests now; re-verified both plugins build correctly.
- A tenth review round confirmed that fix and found one more real,
  narrower issue plus 3 documentation-process/style corrections:
  `_read_sources_table` called `.get()` on `[tool]` and `[tool.uv]` before
  checking their own types, so a structurally valid-but-malformed TOML
  document (e.g. `tool = []`) raised an uncaught `AttributeError` instead
  of the documented `ArtifactBuildError` -- especially reachable while
  recursively inspecting a vendored lib, where the top-level
  `uv_editable_problems` guard never runs; fixed by validating each
  intermediate table explicitly, with 2 new regression cases. The 3
  style findings (review-round chronology embedded in non-Journal design
  documentation and in a test comment, per `CONTRIBUTING.md`'s "describe
  current state, not review history" rule) are corrected directly in this
  same diff -- this Phase 2 checklist item and the Wheel-tag semantic
  compatibility Open Design Question entry now describe only the enduring
  technical state, and the egg-info test comment states the invariant
  without naming a review round. 62 unit tests now; re-verified both
  plugins build correctly.
- An eleventh review round found one more instance of the same class of
  bug: `read_project_version` also called `.get()` on `[project]` before
  checking it was a table, raising an uncaught `AttributeError` on a
  malformed-but-TOML-valid manifest -- fixed identically to
  `_read_sources_table`'s own prior fix, with a regression test. 63 unit
  tests now; re-verified both plugins build correctly.
- A twelfth review round found `parse_wheel_filename` could still misparse
  a non-normalized wheel name: PEP 427 normalizes a distribution's own
  `-`/`_`/`.` runs to a single `_` specifically so the filename split is
  unambiguous, but the parser reconstructed `name` by rejoining multiple
  tokens with `-` whenever more than one remained, so a malformed,
  unnormalized name like `demo-pkg` in `demo-pkg-1.2.3-py3-none-any.whl`
  was silently accepted as `name="demo", version="pkg"`. Fixed by treating
  `name` as always exactly the first token (never rejoined) and requiring
  `version` to look like a real version (start with a digit, per PEP 440)
  -- both properties a well-formed wheel always has, closing the
  ambiguity rather than guessing. 64 unit tests now; re-verified both
  plugins build correctly. This slice has now gone through 12 automated
  review rounds, each finding genuine, progressively narrower issues -- a
  pattern consistent with this effort's own documented review history on
  its original design PR.
- **Not yet done** (explicitly out of scope for this slice, named in the
  Phase 2 checklist): wiring this into the real `promote_release.py`
  pipeline; a per-promotion-run shared build-toolchain lock (this slice
  builds each wheel via the normal isolated PEP 517 build rather than a
  pre-resolved, pinned one -- `build_toolchain` here records whatever the
  ambient build actually used, which is correct per-wheel but does not yet
  guarantee one shared value across a whole promotion run); the
  third-party dependency-closure resolution/lag-tolerant selection; and
  the trust/publication contract (attestation, GitHub Release channel).
  **Next:** pick up one of those as the next Phase 2 slice.

### 2026-10-02 - Phase 1 spike run: governed-feed resolution proven, lag measured, timing/storage baselined

- Built real wheels for `agent-bridge` + its 9 materialized vendored libs
  via `uv build --wheel`, then installed into fresh venvs using a configured
  package index, comparing the wheel-based path against today's from-source
  install.
- Proved configured-index-only resolution: searched the full verbose install
  log for every contacted host and confirmed that third-party dependencies
  used the selected index without accessing an unconfigured registry.
- Measured feed propagation lag against PyPI's real release history for 3
  dependencies: fastapi ~65 days behind (2 minor versions), pydantic and
  uvicorn ~0 days (feed had PyPI's actual latest). **This corrects the
  effort's original "~1 week" lag assumption** -- lag is per-package and
  variable, not a fixed constant; revised the Lag-tolerant version
  selection Open Design Question to recommend a dynamic, feed-queried
  admission check instead of a static age window.
- Measured timing: cold install 20.6s (wheel) vs 24.4s (source, ~16%
  faster); warm install 5.7s (wheel) vs 15.2s (source, ~63%/2.7x faster).
  First-party wheel storage (~0.89 MiB for 10 wheels) is a small fraction
  of total installed footprint (~14.8 MiB venv).
- Full method and tables recorded in Proposal. Checked off all 4 Phase 1
  plan items; noted two follow-ups not yet measured (network byte/request
  counts, and a larger/heavier plugin than agent-bridge for the cold-case
  comparison).
- **All 7 Open Design Questions now have a concrete, committed direction,
  and Phase 1's spike has produced real measured evidence** -- both
  alternative completion-gate conditions for this leg are satisfied.
  **Next:** Phase 2 implementation can begin (promotion-side wheel
  building, manifest/attestation, publication) informed by this evidence.

### 2026-10-02 - Build hermeticity resolved; all 6 of 7 questions now concrete

- Surveyed every `pyproject.toml` under `plugins/` and `libs/` (43 files):
  all use `setuptools.build_meta` with an open-floor `requires` (`>=68.0`,
  `>=83.0.0`, or `>=84.0.0`) -- confirmed single-backend, simplifying the
  fix to one shared build-toolchain lock rather than a per-backend scheme.
- Resolved **build hermeticity**: promotion resolves and records one
  governed-feed-sourced build-toolchain lock per run, builds every wheel
  `--no-build-isolation` against it, and folds the lock's hash into each
  artifact's identity alongside the existing payload/platform/arch/ABI
  fields. See the Open Design Questions entry for the full reasoning.
- **Remaining:** Phase 1's spike (governed-feed-only install + timing
  baseline) is the only item not yet started. All 7 Open Design Questions
  now have a concrete, committed direction; Phase 2 implementation can
  begin drafting the promotion-side changes once Phase 1 produces its
  baseline evidence.

### 2026-10-01 - Four Open Design Questions resolved concretely

- Read `.github/workflows/validate-and-promote.yml`'s `promote` job in full
  (the `main-promotion` environment, `APERTURE_RELEASE_TOKEN` scope and
  comments, and the `release/promote-<run id>` branch + squash-merge flow),
  `ci.yml`'s existing `psmux` GitHub Release consumption, and
  `tools/materialize_main.py`'s `materialize_uv_editable_ref_into()` /
  `materialized_libs` enumeration, per the Open Design Questions section's
  own instruction to verify against the real configuration rather than
  assume.
- Resolved **trust root** and **credential separation** together: the
  promotion PAT that can write `main` must not be the same credential that
  signs/attests the published artifact; GitHub Artifact Attestations
  (Sigstore/OIDC, `actions/attest-build-provenance`) is the concrete
  mechanism, run from a job scoped to `id-token: write` only, separate from
  the job holding `APERTURE_RELEASE_TOKEN`. Neither exists in this repo's
  workflows yet -- confirmed net-new for Phase 2.
- Resolved **vendored first-party libs**: reuse `materialize_main.py`'s
  existing `materialized_libs` enumeration directly rather than re-deriving
  which `libs/<lib>` trees need their own wheel.
- Resolved **publication channel**: GitHub Release assets, validated against
  the existing `psmux` download precedent in `ci.yml` rather than assumed
  from scratch.
- **Still open:** build hermeticity (next in queue -- needs each plugin's/
  lib's resolved build-tool closure folded into artifact identity). Phase 1
  spike (governed-feed-only install + timing baseline) has not started.

### 2026-10-01 - Kickoff and review

- Effort created after reconciling against existing work (agent-index
  client/server split already landed elsewhere; installer execution,
  installation-cell ownership, and deferred provisioning owned by adjacent
  efforts). Scoped to the genuinely missing supply-chain layer.
- Seven rounds of automated PR review surfaced real, substantive design
  gaps in the original fully-elaborated draft: a promotion-side feed check
  that can't actually certify per-consumer installability; a closure
  resolver that would routinely pin versions ahead of a lagging governed
  feed; a missing accounting for vendored first-party `libs/<lib>`
  dependencies; no artifact publication channel; an incorrect `main`/`dev`
  trust-root claim; an unresolved credential-separation gap in the trust
  root; and a build-hermeticity gap in artifact identity. Rather than
  continue elaborating each fix inline through further review rounds, this
  document was deliberately scaled back to a lean plan: the findings above
  are preserved as named **Open Design Questions** to resolve concretely
  during Phase 2 implementation, instead of being pre-solved (and
  re-litigated) at the planning stage.
