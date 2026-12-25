# Command entry coverage inventory

Parent: [Discoverable Command Errors](README.md). Tracking: #14336.
This maps implementation owners; it is not evidence that full tracing is
already implemented or installed.

## Portable source owners

| Family | Canonical producer or entry owner | Required integration |
|----------|-------------------------------|----------------------|
| Worktree launch and resume, first expanded slice | Manager launch confirmation/attempt journal, `bin/launch-session.*`, Worktrees `launch_attempt`, `launch_execution`, native observations and existing activity/diagnostic owners | Retain correlated stages and privacy-safe causal detail beyond temporary setup-log cleanup; cover early refusal, successful launch and unknown terminal outcomes without copying protected prompts or taking over launch authority. |
| Published payload shims | `libs/payload-invocation/generate.py` and its POSIX, PowerShell and CMD templates; plugin `payload-invocation.json` declarations | Extend the producer and materialization closure, not individual generated copies. The initial inventory has 13 manifests and 18 commands. |
| Required-context dispatch | The twelve context-aware manifests' plugin-owned `runtime-gate.*` or `invoke-payload-runtime.*` dispatchers | Native errors before Python require an entry adapter; a payload-template-only change is incomplete. |
| Project shortcuts | `plugins/agent-worktrees/src/agent_worktrees/project_command_templates.py`, selected by `installer.py` | Cover current project shortcuts without rewriting historical recognition-only templates or changing the receiving command grammar. |
| Legacy compatibility commands | Plugin installers' native wrapper publication and Worktrees' checked-in `bin` sources | Treat each still-supported direct entry as a real ingress, even when a newer payload path exists. |
| Versioned application commands | `libs/installer-engine/runtime_application_binstubs.py`: setup, slot and global binstubs | Record missing/invalid selection, staging, UV and launch failures through the shared application producer, including Manager. |
| Application materialization | `tools/runtime_application_project.py` and `tools/materialize_source_applications.py` consume that application producer | Generated candidates must contain the admitted diagnostic support; do not add a competing Manager-specific launcher. |
| Bootstrap/native capture | Payload Invocation runtime admission and Installer Engine `bootstrap-python.ps1`, `bootstrap-uv.ps1`, `bootstrap-capture.ps1` | Compose native early-error/completion/Job outcomes with #8370 rather than placing a second supervisor around them. |
| Payload-local Node commands | Remote Driver's handwritten `bin/control-session.mjs` and `bin/list-sessions.mjs` | Both are actual independent Node CLI entries, not Invocation-generated shims. Extend their restricted error/result owners and native Node tests. Bridge's separately composed receiving projection remains an independent artifact/coverage item. |
| Repository-development commands | `tools/run-python`, `tools/run-python.ps1`, `tools/run-python.cmd`, `tools/run-tests` and `tools/check-pre-uv-tier`, introduced by #14371 | These are repository-owned command wrappers, not published Invocation payloads. Cover native prerequisite errors and the actual forwarded Python/script boundary without changing pinned-interpreter, dependency-seasoning, cwd, argument or POSIX `exec` behavior. |

`tools/materialize_payload_invocation.py` regenerates declared payload outputs
and checks competing destinations. Its candidate closure and each producer's
packaging inputs must include the same diagnostic implementation.

The bounded top-level plugin `bin` and manifest inventory found no additional
portable arbitrary-harness binstub generator. Context Handoff separately
publishes `extensions/context-handoff/handoff-cli.mjs` as a direct payload-local
fallback CLI, explicitly without a PATH binstub. Efforts' policy emitters are
direct scripts; Visions declares skills rather than commands. Retain these
distinctions in coverage rather than counting a Python-shim change as Node
coverage or silently ignoring the actual Remote Driver entries.

Bridge's `receiving_bundle.py` composes a compact copy of the Node entries from
its own packaged-asset declaration. Standalone payload qualification does not
qualify that copy. The driver still owes that receiving owner a complete native
binding/capture-resource composition and actual failure/discovery controls.
Until it is adopted, missing optional diagnostics must remain explicitly
unavailable without changing the existing control result; do not count that
projection as covered.

The repository-development family arrived after the initial inventory. Its
native prerequisite failures currently print and exit; neither an `exec uv`
handoff nor its use by CI establishes retained error coverage. It remains an
explicit open implementation/qualification item, not an exemption because the
commands are repository-local.

Bridge's `runtime-gate.sh` / `runtime-gate.ps1` now compose the already published
native resource owner for explicit context/support/runtime refusals, first-use
driver failures, and unhandled native entry errors. PowerShell additionally
observes the forwarded application's nonzero result. Both gates now select the
already published same-interpreter archive for ordinary module dispatch, so
receiving nonzero exits, exception classes and explicit producer reports remain
observable after POSIX `exec`. Readiness keeps its isolated probe protocol.
On Windows, archive-backed entries additionally observe fixed stdlib parser/logging/thread/
unraisable metadata through the existing bounded writer; no callback writes to
storage. POSIX automatic activation remains unqualified and disabled, with
explicit/terminal evidence and native fork/signal owners unchanged.

The remaining handwritten required-context gates now adopt the same optional
archive/native resource composition: Worktrees, MCP, Vault, Index, CodeSpaces,
Containers, Machines, Dispatch, Logger, SSH and Pull Requests. Pull Requests'
existing cell adapter also forwards its selected application through the archive.
Budget Guidance has no separate handwritten gate; its generated command remains
with Invocation. Logger aliases share their fixed producer identity. These
adapters preserve selected interpreters, readiness/health isolation, first-use
policy, native argument/stream/result behavior and existing process custody.
Missing optional assets preserve the original operation with explicit unavailable
evidence. Source adoption does not establish a release, installed coverage, POSIX
automatic reporting or backend acceptance.

Legacy/service entries, project and application producers, development wrappers,
separate receiving projections and errors without an adopted report retain their
individual implementation/qualification gates.

## Existing implementation seams

The Windows same-interpreter archive entry can reuse its qualified automatic
report writer for application start, observed return and unknown outcomes,
including successful commands. This adds no actor and does not qualify every
producer that could package the archive. Reader capability, actual entry use
and containing release remain separate. The unqualified POSIX automatic worker
must remain disabled; its explicit/error entry paths are not rewritten.

The Bash launcher's existing `update_telemetry.shell` formatter now opts into
retained fixed setup scopes when the selected SDK supports `record_trace`
and its nonblocking-lock/log-owned-warning options.
It uses the inherited launch ID and existing private command-evidence owner,
without copying the temporary human log or starting another helper. Missing
support is explicit. This is setup-phase producer adoption only, not the full
launch/resume or PowerShell integration, pre-admission coverage, a release or
installed proof.

- `process_telemetry.diagnostic_logs.DiagnosticLog` already supplies retained,
  attributed diagnostic persistence under an explicit owner directory/custody.
  It does not discover a command's root or intercept its failures.
- `agent_procutil.diagnostics` supplies bounded/redacted text, structured error
  selection and stderr hints. Its refusal to copy opaque stdout is intentional.
- `update_telemetry.human.native_output` is an explicit known-human framing
  adapter, not protocol-safe general capture. Keep ordinary inherited streams.
- Installer Engine's native bootstrap capture already owns correlated child
  completion and Job retirement. Extend its existing error/result seam.
- Existing boot-phase traces are not terminal command-error coverage, and
  logging must not create an absent legacy runtime merely to obtain a sink.

The shared contract belongs in these existing evidence/entry owners. Native
adapters must be usable before the application's Python environment exists;
runtime adapters then capture parser, exception and reported-error context
inside the selected process.

## Adopter integration

Repository-owned generators can emit managed Python, stdlib Python, trusted
system-Python, PowerShell and Bash commands. Bootstrap/root-development/setup
entries and manually maintained exceptions may sit outside their manifest.
Each adopting repository must map these to the same diagnostic contract through
its own reviewed generator and dependency/packaging owners. Their private
inventory and deployment evidence remain local to that repository.

Do not silently count a project shortcut as an adopter-owned implementation:
the portable project-command producer above owns that entry.

## Compatibility controls

- POSIX `exec` paths retain PID/signal semantics.
- PowerShell stderr forwarding must not accidentally promote native stderr
  into a terminating ancestor-script error.
- Preserve the declared distinction between PowerShell object input and raw
  redirected native stdin.
- Leave protocol streams unchanged; do not use human progress framing as a
  generic stderr archival mechanism.
- Observe direct-child completion through its existing owner rather than wait
  indefinitely for a retained descendant to close an inherited pipe.
- Do not rewrite an executing CMD wrapper in place or change its byte-offset
  continuation semantics.

## Focused validation homes

- Payload Invocation: `tests/test_generate.py` and
  `tests/test_command_lifecycle_stdio.py`, including actual first-use failure,
  stdout/stderr, interruption and child/Job controls.
- Application binstubs: `tools/test_runtime_application_binstub_paths.py` and
  `tools/test_runtime_application_binstubs.py`.
- Plugin ingress: each changed plugin's `tests/test_payload_invocation.py`;
  Worktrees' installer/global-publication tests.
- Node ingress: Remote Driver's `tests/control-client.test.mjs` and
  `tests/listing-control.test.mjs`. Context Handoff's separately inventoried
  direct CLI retains its parity, timeout and crash-diagnostic controls.
- Repository-development ingress: `tools/test_run_python_wrappers.py` and
  `tools/test_check_pre_uv_tier.py`, with the existing plugin/standalone test
  runner controls protecting their delegated execution.
- Adopters: their generator parity, actual forwarded stdin/Unicode/exit,
  bootstrap error and setup-result protocol tests.

Add focused regressions that fail without the new behavior. Keep the finite
native acceptance packet separate from required unit CI and record any
unqualified family as an open completion gate, never as inferred coverage.
