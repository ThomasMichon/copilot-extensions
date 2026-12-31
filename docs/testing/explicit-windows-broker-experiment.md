# Explicit Windows broker experiment

`installation-context-acceptance.yml` has a manual `windows_broker_probe` input.
It selects only the credential-free probe on a disposable hosted Windows
runner, with no package installation, persistent trigger, elevated principal
or shared-host change. The PowerShell entrypoint refuses without explicit
ephemeral-CI consent. Its newly created S4U task has a one-minute execution
limit, a unique owned name and no saved password; cleanup stops only its own
instances and deletes only that registration.

Two activations compare the scheduler instance's engine PID with the native
named-pipe creator and birth-pinned broker process. Each attempts suspended
child breakaway, refuses any remaining Job membership and checks actual child
execution/control after finite broker exit. `result.json` records unsupported
outcomes and positive cleanup separately; a skipped or unavailable mechanism
is not a pass.

This is an API/capability experiment, not a production broker, authenticated
IPC, nested caller-Job survival, interactive-desktop visibility or installed
lifecycle qualification. The private synthetic pipe carries no credentials.
The reviewed broker contract still owns those separate acceptance gates.

After that capability probe, the same explicitly selected disposable job runs
`windows_broker_protocol_acceptance.py`. It copies the canonical broker and
transport sources into an owned immutable fixture directory without installing
packages. The fixture uses the production registration, native pipe protocol
and native handle transfer twice, closes two nested caller cleanup Jobs after
adoption, and checks the actual resident's argv, environment, cwd, split logs,
own-console visibility, continued execution and native retirement.
The installed caller uses public `spawn_daemon`, not a direct-only transport
shortcut. A separate shared execution-driver control calls actual `ensure_worker`
and `drain`: startup must acknowledge before a synthetic installer gate opens,
the worker must survive closure of both submitting Jobs, equivalent pending
and active requests must coalesce, and distinct project contexts and unsets
must complete sequentially before the finite worker exits. These are synthetic
products, not a real Manager update, maintenance rollout or controller activation.
An incomplete worker phase cannot report confirmed overall cleanup.
The same adopted fixture runs `retirement_custody_acceptance.qualify`:
two actual caller Job deaths after native pause must resume the original
external target and settle the outside-caller-Job custodian. Queries name both
nested caller Jobs; the helper's separate disposable expiry Job remains enabled.
A contained-mode negative control must keep the helper inside both caller Jobs. The existing desktop
witness covers all three cycles; none qualifies an installed-host teardown.
It also terminates a separate publishing interpreter without Python cleanup
after Task replacement and after configuration publication. Each control must
leave durable intent, refuse ordinary launch admission, and restore the prior
Task/configuration through explicit installer recovery before continuing.
The action generations use canonical runtime retention helpers. Between each
interruption and recovery, real GC must remove an unrelated control slot while
preserving both recovery generations after the publishing process has died.
After recovery, the old action directory is collected before the second
activation; the independent fixture controller remains available. Uninstall
must release the settled registration's durable references.
`protocol-result.json` reports this result and cleanup independently of the
earlier capability probe; either failure rejects the job. Ordinary contained
units never register a task. This lane is still synthetic source qualification,
not permission to adopt or update a broker on a shared host.

The separately selected `windows_broker_consumers` lane has a 15-minute cap
and constructs actual Worktrees, SSH and Manager runtimes in a credential-free
disposable profile. It exercises automatic maintenance, equivalent-request
coalescing, distinct project delivery and manual exclusion through the real
installer. After stopping the resident, two actual installed Manager
`LiveLoader` readers recover concurrently; both caller Jobs close before two
resident health observations. Two cold cycles must pass, followed by canonical
resident shutdown and all three installers' owned cleanup. This is the actual
Worktrees pivot data path, not a full interactive Picker run or shared-host
rollout. Admitted cold recovery and an authenticated resident's valid `unready`
response without an advisory roster must remain retryable, including the
initial read of a concurrent caller. The live caller does not launch another
resident; malformed live peers and refused launches do not gain that retry.

For native daemon qualification alone, dispatch
`installation-context-acceptance.yml` with `native_daemon_exit=true` on the
candidate ref. This selects only `native-daemon-exit-windows`, not broker,
Worktrees/Manager recovery or the default diagnostic matrix. It exercises both
native daemon test files in a disposable Windows profile: two cycles of signed,
positive, throwing and successful target statuses require application `finally`
cleanup before observing exit; refusal, original Job custody and pre-acknowledgement
cleanup controls remain active. Worker completion, outer subprocess and test
deadlines remain 15, 30 and 60 seconds respectively. The 15-minute job includes
tooling preparation; its canonical runner has a 600-second suite bound and
720-second aggregate bound. This is source qualification, not installed-host
reconstruction, whole-product acceptance or rollout.
