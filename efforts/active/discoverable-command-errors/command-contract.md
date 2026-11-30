# Command execution trace and error evidence contract

Parent: [Discoverable Command Errors](README.md). Tracking: #14336 under #8377.
This is the implementation/acceptance contract. The parent records delivered
slices and remaining coverage; this document is not a universal implementation
claim or authorization to activate logging on a shared service.

## What must remain after the terminal disappears

Every supported command invocation, successful or not, must retain enough local
evidence to answer:

1. Which command/component ran, when, and through which selected implementation?
2. Which entry/bootstrap, parser, application, delegated/native and completion
   stages started, completed, failed or lost observation?
3. What was the actual sanitized error, and what primary result was observed?
4. Which related owner record contains deeper evidence, if it exists?
5. Is the capture complete, truncated, unavailable or of unknown completion?

Full tracing means a reconstructable execution trail, not merely an error
counter, exit status, sampled failure, or a switch the operator must remember
before reporting a bug. Success, refusal, interruption and unknown completion
are first-class outcomes. It does not mean recording all arguments, prompts,
stdin, exception locals or arbitrary application output.

A bare `engine-error`, an exit code without the available inner cause, a
zero-returned wrapper or an undated warning is not sufficient causal evidence.
Do not fabricate an inner cause that the owner never observed.

Use the existing installation/configuration and diagnostic location owners.
Standalone command use must not require a collector, daemon, Gateway, working
application environment or access to the prior agent's session. A newer
payload must not require a new argument on an older receiving command merely
to enable its own diagnostics.

## Coverage

| Boundary | Required evidence |
|----------|-------------------|
| Every invocation | Stable invocation identity, observed start, owning component/source, ordered stages and observed terminal outcome; successful invocations are retained too |
| Native entry and bootstrap | Resolution/selection errors before the application interpreter or parser; a useful native fallback when application logging cannot initialize |
| Parser | Invalid syntax/value diagnostics and observed result, without private argument or prompt disclosure |
| Application | Caught error reports, uncaught failures and error-level structured events, including errors followed by exit zero |
| Native/delegated invocation | Actual available child error and result through its existing process owner, retaining stream/cancellation/lifetime semantics |
| Interactive or process-replacing entry | Producer-owned diagnostics without replacing the terminal with a pipe or implying that handoff means backend success |
| Interrupted or incomplete observation | Explicit unknown/incomplete evidence; no synthesized success, inferred error cause or automatic replay |
| Nested command | Distinct child invocation linked to its actual parent, existing attempt and launch identities without persisting command-line payloads or creating a second operation authority |

## Launch and resume first

The first expanded delivery closes the Worktree Manager and Worktrees
launch/resume path before advancing the other inventoried families.
Compose these existing authorities:

| Evidence | Existing owner and required composition |
|----------|-----------------------------------------|
| Confirmed action and selected target | Manager's launch-attempt journal (#8375); reference the existing attempt without copying its protected input |
| Resolution and target admission | Worktrees `launch_attempt`, `launch_request` and returned owner receipts; retain distinct refusal, plan-ready and admitted observations |
| Execution and native child | `launch_execution`, `launch_native_observation` and their existing process owners; distinguish launcher start, backend start, process return and unknown observation |
| Detailed setup stages | Manager's native `launch-session.ps1` / `.sh` and their setup/progress writers; retained producer-shaped detail must outlive temporary setup logs |
| Coarse lifecycle and cutover | Existing activity and handoff-trace owners; link their identities rather than flooding coarse activity with verbose messages |
| Later-agent inspection | Compose the existing attempt/diagnostic readers into bounded discovery by time, command, worktree and known attempt/launch identity |

One user action may create several execution legs; an SSH return, allocated
worktree, process start or successfully returned wrapper is not proof of backend
or prompt acceptance. Preserve the actual observer and source machine on every
leg. Keep existing identities distinct and link them explicitly; do not mint a
replacement attempt to fill a missing receipt. Unsupported acceptance evidence
remains unknown rather than blocking truthful tracing or becoming invented proof.

The producer records diagnostic-only stages before and after each meaningful
boundary without becoming a launch queue, admission bypass or replay owner.
Repository hosting policy remains authoritative: Manager setup logs and trace
files still cannot be created before target admission. Cover early refusals
through an already-permitted command-entry diagnostic owner, or report its
unavailable coverage explicitly until that owner is qualified. Do not initialize
the denied target or run setup merely to obtain a log.

The launch journal's protected prompt retention and explicit prompt retrieval
remain with #8375. General traces and default inspection never copy prompt
documents or invoke private-input expiry/maintenance as a side effect of joining
metadata. This effort does not claim #8375's separate prompt-acceptance gates.

Coverage starts when an owned entry can execute. A platform refusing to execute
the first instruction, a power loss or unavailable storage cannot be turned into
a durable-success claim. Document that boundary and expose missing/degraded
coverage rather than silently treating it as an error-free invocation.

## Storage, privacy and discovery

- Keep command evidence local and private by default. No automatic upload or
  optional telemetry sink is necessary for basic diagnostic retrieval.
- Retain UTC timestamps, fixed command identity, observed phase/result,
  elapsed timing where observed, bounded diagnostic context and existing
  invocation/parent/attempt/launch/source facts.
- Never persist stdin, full argv, private prompt fields, credentials, whole
  environments, exception locals or arbitrary structured-request bodies.
  Compose existing redaction and privacy shaping before persistence.
- Preserve a useful cause without claiming that an arbitrary raw stderr
  capture is inherently safe. Streams that can contain sensitive input need
  their actual producer's shaping, not a second unreviewed archive.
- Retain available causal diagnostics, not only a fixed generic classification.
  Producer-approved messages, numeric/native errors and stack frame locations
  without locals can provide context; otherwise expose an existing protected
  diagnostic reference and its availability. Never fabricate detail or silently
  describe metadata-only capture as a full diagnostic trace.
- Keep evidence append/concurrency safe and bounded. Truncation, abandoned
  records, interrupted writes and storage errors are visible limitations.
- Reuse #8377's elapsed diagnostic retention and #8370's protected installer
  custody. An incomplete operational request is not a disposable log file.
- Read-only discovery identifies recent command executions and errors, selected
  and fallback paths, historical segments, source identity and unavailable coverage.
  Missing storage stays missing; inspection must not provision or repair it.
- Test discovery through a fresh process/session that has no cached path from
  the failing invocation. Manual console scraping is not the retrieval API.
- Retain traces through the diagnostic owner's elapsed-age policy, independently
  of temporary setup-file cleanup, reboot or ten subsequent launches. Do not
  convert the coarse activity log or the cutover-only handoff log into a second
  verbose store. Missing, truncated and unsupported historical sources stay
  visible; inspection cannot turn an old metadata-only record into a full trace.

## Compatibility and cost

Expand the existing writer/reader support before migrating producers. A new
retained trace format declares its schema and support through the actual
selected owner, independently of package-version equality. Existing error-only
or metadata-only history remains readable but explicitly incomplete for this
contract; missing support never authorizes a required new flag on an older
receiver, silent data loss, another runtime search or command replay.

Keep protocol stdout byte-for-byte unchanged. Do not mix path announcements or
diagnostic envelopes into JSON, IPC, binary output or another command's stdin.
Existing human stderr remains useful; diagnostic lookup must not depend on
adding another message to a machine-readable protocol.

Keep interactive TTY detection, inherited/binary stdin, progressive output,
Unicode and argument fidelity. Do not replace every `exec` with a generic
capturing supervisor, serialize stdout/stderr draining, await descendant-held
pipe EOF indefinitely, detach bounded children, or weaken Windows Job custody.
Extend the process/entry owner that already knows whether it is an ordinary
command, interactive handoff or independent daemon.

Do not download a prerequisite, start a daemon, scan all historical logs or
spawn an extra full interpreter merely to log an ordinary command. Measure
added cold/warm invocation work and emission cost using the existing native
qualification lanes. Bound retained context and reader work, not the command's
legitimate execution time.
Do not invoke a full helper process for each successful command or trace stage.
Extend the already-running entry, resolver, formatter and process owners.
Qualify thread/fork/exec/shutdown behavior before enabling an asynchronous owner
on a platform; the unqualified POSIX automatic-report prototype is not a
prerequisite that can be silently activated by this trace expansion.

An exiting standalone command whose runtime cannot meet the native storage
contract in-process may use the performance pattern's
[bounded error-only persistence exception](../../../docs/patterns/performance-measurement.md#standalone-command-error-boundary).
Its caller qualification is required separately from provider qualification;
the exception never adds a successful-command helper or a recurring reporter.

Logging initialization or persistence failure must preserve the primary command
result and expose degraded evidence through an appropriate existing stderr or
structured owner status. It must not turn a successful effect into a
retry-shaped command failure or hide an original nonzero result.

## Acceptance

The finite source inventory must map every entry family to its implementation
owner and native tests. Generator conformance protects against a future
uncovered command being added. Prove ordinary success and early failure,
zero-exit error reporting, nested calls, private data exclusion, failed logging,
concurrent writes, fresh-session retrieval, streaming and process lifetime.
Keep source tests, released artifacts and authorized installed proof separate.

For the first launch/resume slice, use fixture-owned local and remote process
boundaries to cover success, admission refusal, resolver failure, setup failure,
native spawn failure, cancellation and missing terminal observation. Remove
the original temporary setup log and run more than ten later synthetic attempts;
a fresh reader must still reconstruct the selected attempt's reached stages and
diagnostic references without prompts or remembered absolute paths. Test
pre-allocation attempts, parent/child and cross-machine joins, old metadata-only
records, unavailable sources, bounded reads and secret/prompt canaries. Preserve
required unit-only CI; real native lifecycle and latency matrices stay in their
existing explicit qualification lanes.
